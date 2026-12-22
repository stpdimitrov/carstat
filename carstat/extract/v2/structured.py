"""Candidate entry lists from the data a page carries for machines: no guessing at the layout.

Sources: JSON-LD (ItemList, and anything with offers: Product, Offer, ...), <script type="application/json"> (Next.js
__NEXT_DATA__, Nuxt __NUXT_DATA__, ...), inline state assignments (window.__INITIAL_STATE__ = {...},
__PRELOADED_STATE__, __APOLLO_STATE__, any `x = {...}` in a large inline script) and Next.js flight data
(self.__next_f.push). Every list of objects found becomes a candidate; validate.py decides which one is the
listing.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urljoin, urlsplit

from carstat.extract.embedded import _entry_lists, _flat, _resolve

_SCRIPT = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.I | re.S)
_TYPE = re.compile(r"""type\s*=\s*["']?([\w/+.-]+)""", re.I)
_ASSIGN = re.compile(r"(?:window\.|self\.|var\s+|let\s+|const\s+)?[\w$.\[\]\"']{2,80}\s*=\s*(?=[\[{])")
_PARSE_CALL = re.compile(r"JSON\.parse\(\s*(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*')\s*\)", re.S)
_FLIGHT = re.compile(r"self\.__next_f\.push\(\s*(\[.*?\])\s*\)\s*;?\s*$", re.S)
_MIN_INLINE = 2_000  # inline scripts smaller than this don't carry a listing
_DECODER = json.JSONDecoder()

TITLE_KEYS = ("title", "heading", "headline", "name", "subject", "label")
URL_KEYS = (
    "url", "href", "link", "permalink", "seo_url", "seourl", "canonical_url", "canonicalurl", "detail_url",
    "detailurl", "detailpageurl", "vipurl", "vip_url", "adurl", "itemurl", "listingurl", "weburl", "shareurl",
    "relative_url", "relativeurl", "path", "slug",
)  # fmt: skip
BRAND_KEYS = ("make", "brand", "manufacturer", "makename", "make_name", "brandname")
MODEL_KEYS = ("model", "modelname", "model_name", "series")
VARIANT_KEYS = ("version", "variant", "trim", "modelversion", "subtitle", "sub_title")
MAX_FIELDS = 30
_ASSET = re.compile(r"\.(?:jpe?g|png|webp|gif|svg|avif|js|css|json|woff2?)(?:$|\?)", re.I)


def _last(k: str) -> str:
    return re.sub(r"[^a-z0-9_]", "", k.lower().rsplit(".", 1)[-1])


def _get(row: dict[str, Any], keys: tuple[str, ...]) -> Any:
    low: dict[str, Any] = {}
    for k, v in row.items():
        low.setdefault(_last(k), v)
    for k in keys:
        if k in low:
            return low[k]
    return None


def _same_site(a: str | None, b: str | None) -> bool:
    def site(h: str | None) -> str:
        parts = (h or "").lower().removeprefix("www.").split(".")
        return ".".join(parts[-3:] if len(parts) > 2 and len(parts[-2]) <= 3 else parts[-2:])

    return bool(a and b) and site(a) == site(b)


def _url_of(row: dict[str, Any], base_url: str, page_html: str) -> str | None:
    """The entry's own page: a named url field first, else any same-site page address among its values."""
    link = _get(row, URL_KEYS)
    cands: list[str] = []
    if isinstance(link, str) and len(link) > 1:
        cands.append(link)
    # {"urls": {"default": "https://..."}}, {"links": {"self": "/x/123"}}: a page address under another name
    named = [(k, v) for k, v in row.items() if isinstance(v, str) and re.search(r"url|link|href", k, re.I)]
    cands += [v for _k, v in named]
    cands += [v for v in row.values() if isinstance(v, str) and v.startswith(("http://", "https://"))]
    host = urlsplit(base_url).hostname
    for c in cands:
        c = c.strip()
        if " " in c or _ASSET.search(c):
            continue
        url = _resolve(c, base_url, page_html) if not c.startswith(("http", "/")) else urljoin(base_url, c)
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and _same_site(parts.hostname, host) and parts.path not in ("", "/"):
            return url
    return None


def _scalar(v: Any) -> Any:
    return v if isinstance(v, (str, int, float)) and not isinstance(v, bool) else None


def _field_name(k: str) -> str:
    """{"price": {"amount": 9}} -> price; {"odo": {"value": 9}} -> odo; "a.b.c" -> c."""
    parts = [_last(p) for p in k.split(".") if p]
    if len(parts) > 1 and parts[-1] in ("value", "amount", "name", "text", "label", "formatted", "raw"):
        return parts[-2]
    return parts[-1] if parts else k


def row_to_item(entry: dict[str, Any], base_url: str, page_html: str = "") -> dict[str, Any] | None:
    """One JSON entry as an item: title (or brand + model + version), url, price, id, its other short fields
    under their own names (for the normalizer's schemas), and a text of them all."""
    row = _flat(entry)
    if len(row) < 3:
        return None
    title = _get(row, TITLE_KEYS)
    brand, model = _get(row, BRAND_KEYS), _get(row, MODEL_KEYS)
    if isinstance(brand, str) and isinstance(model, str) and (not isinstance(title, str) or len(title) < 3):
        variant = _get(row, VARIANT_KEYS)
        title = " ".join(str(x) for x in (brand, model, variant) if isinstance(x, str) and x)
    if not isinstance(title, str) or len(title.strip()) < 3:
        return None
    item: dict[str, Any] = {"title": " ".join(title.split())[:300]}
    if url := _url_of(row, base_url, page_html):
        item["url"] = url
    price = next((v for k, v in row.items() if "price" in k.lower() and _scalar(v) is not None), None)
    if price is not None:
        item["price"] = price
    ident = _get(row, ("id", "adid", "advertid", "listingid", "uuid", "itemid"))
    if _scalar(ident) is not None:
        item["id"] = str(ident)
    for k, v in row.items():
        if len(item) >= MAX_FIELDS:
            break
        if _scalar(v) is None or len(str(v)) > 120 or str(v).startswith(("http", "/")):
            continue
        item.setdefault(_field_name(k), v)
    rest = [
        f"{_field_name(k)}: {v}"
        for k, v in row.items()
        if _scalar(v) is not None and 0 < len(str(v)) <= 80 and v != title and not str(v).startswith(("http", "/"))
    ]
    if rest:
        item["text"] = " | ".join(rest[:25])
    return item


def rows_to_items(entries: list[dict[str, Any]], base_url: str, page_html: str = "") -> list[dict[str, Any]]:
    return [i for i in (row_to_item(e, base_url, page_html) for e in entries[:300]) if i]


# -- JSON-LD ------------------------------------------------------------------------------------------------


def _types(o: dict[str, Any]) -> set[str]:
    t = o.get("@type")
    return {str(x).lower() for x in (t if isinstance(t, list) else [t]) if x}


_LD_ENTRY = {"product", "offer", "individualproduct", "listitem", "event", "jobposting", "place", "creativework"}


def _ld_item(o: dict[str, Any], base_url: str) -> dict[str, Any] | None:
    if "listitem" in _types(o):
        inner = o.get("item")
        if isinstance(inner, dict):
            got = _ld_item(inner, base_url)
            if got and not got.get("url") and isinstance(o.get("url"), str):
                got["url"] = urljoin(base_url, o["url"])
            return got
        if isinstance(o.get("url"), str) and isinstance(o.get("name"), str):
            return {"title": o["name"], "url": urljoin(base_url, o["url"])}
        return None
    offers = o.get("offers")
    offer = offers[0] if isinstance(offers, list) and offers else offers
    item = row_to_item({k: v for k, v in o.items() if k != "offers"}, base_url) or {}
    name = o.get("name")
    brand = o.get("brand")
    brand_name = brand.get("name") if isinstance(brand, dict) else brand
    model = o.get("model")
    model_name = model.get("name") if isinstance(model, dict) else model
    if not isinstance(name, str) and isinstance(brand_name, str) and isinstance(model_name, str):
        name = f"{brand_name} {model_name}"
    if not isinstance(name, str):
        return None
    item["title"] = " ".join(name.split())
    url = o.get("url") or (offer.get("url") if isinstance(offer, dict) else None)
    if isinstance(url, str):
        item["url"] = urljoin(base_url, url)
    if isinstance(offer, dict):
        if (p := offer.get("price") or offer.get("lowPrice")) is not None:
            item["price"] = p
        if isinstance(offer.get("priceCurrency"), str):
            item["currency"] = offer["priceCurrency"]
    if isinstance(brand_name, str):
        item["brand"] = brand_name
    if isinstance(model_name, str):
        item["model"] = model_name
    return item


def _ld_lists(docs: list[Any], base_url: str) -> list[list[dict[str, Any]]]:
    out: list[list[dict[str, Any]]] = []
    loose: list[dict[str, Any]] = []

    def walk(o: Any, depth: int = 0) -> None:
        if depth > 8:
            return
        if isinstance(o, list):
            for x in o:
                walk(x, depth + 1)
        elif isinstance(o, dict):
            t = _types(o)
            if "itemlist" in t or "offercatalog" in t:
                els = o.get("itemListElement") or o.get("itemListElements") or []
                items = [i for i in (_ld_item(e, base_url) for e in els if isinstance(e, dict)) if i]
                if items:
                    out.append(items)
                return
            if t & _LD_ENTRY or (t and isinstance(o.get("offers"), (dict, list))):
                if got := _ld_item(o, base_url):
                    loose.append(got)
                return
            for v in o.values():
                if isinstance(v, (dict, list)):
                    walk(v, depth + 1)

    walk(docs)
    if len(loose) >= 2:
        out.append(loose)
    return out


# -- page scripts -------------------------------------------------------------------------------------------


def _raw_decode_at(text: str, start: int) -> Any:
    try:
        value, _end = _DECODER.raw_decode(text, start)
        return value
    except ValueError:
        return None


def _flight_values(chunks: list[str]) -> list[Any]:
    """Next.js app-router flight data: `self.__next_f.push([1, "<id>:<json>\\n..."])` strings, joined."""
    text = "".join(chunks)
    out: list[Any] = []
    for line in text.split("\n"):
        m = re.match(r"^[0-9a-z]+:(?:[A-Z]{1,2})?(?=[\[{])", line)
        if m:
            v = _raw_decode_at(line, m.end())
            if v is not None:
                out.append(v)
    return out


def script_values(page_html: str) -> list[tuple[str, Any]]:
    """(source label, JSON value) for every machine-readable blob in the page's scripts."""
    out: list[tuple[str, Any]] = []
    flight: list[str] = []
    for attrs, body in _SCRIPT.findall(page_html):
        if "src=" in attrs.lower() and not body.strip():
            continue
        m = _TYPE.search(attrs)
        typ = (m.group(1).lower() if m else "text/javascript").strip()
        body = body.strip()
        if not body:
            continue
        if typ == "application/ld+json":
            try:
                out.append(("json-ld", json.loads(body)))
            except ValueError:
                continue
        elif typ.endswith("json"):
            try:
                ident = re.search(r"""id\s*=\s*["']?([\w-]+)""", attrs)
                out.append((f"script#{ident.group(1)}" if ident else "json-script", json.loads(body)))
            except ValueError:
                continue
        elif "javascript" in typ or typ == "module":
            if "__next_f.push" in body:
                for fm in _FLIGHT.finditer(body):
                    try:
                        arr = json.loads(fm.group(1))
                    except ValueError:
                        continue
                    if isinstance(arr, list) and len(arr) > 1 and isinstance(arr[1], str):
                        flight.append(arr[1])
                continue
            if len(body) < _MIN_INLINE:
                continue
            for pm in _PARSE_CALL.finditer(body):
                try:
                    inner = json.loads(json.loads(pm.group(1)) if pm.group(1)[0] == '"' else pm.group(1)[1:-1])
                    out.append(("inline JSON.parse", inner))
                except (ValueError, TypeError):
                    continue
            for am in _ASSIGN.finditer(body):
                v = _raw_decode_at(body, am.end())
                if isinstance(v, (dict, list)) and len(json.dumps(v)) >= 200:
                    label = am.group(0).split("=")[0].strip()[:60]
                    out.append((f"inline {label}", v))
    if flight:
        out += [("next flight", v) for v in _flight_values(flight)]
    return out


def candidates(page_html: str, base_url: str) -> list[tuple[str, list[dict[str, Any]]]]:
    """(source, items) for every entry list in the page's structured data."""
    found: list[tuple[str, list[dict[str, Any]]]] = []
    lds: list[Any] = []
    for label, value in script_values(page_html):
        if label == "json-ld":
            lds.append(value)
            continue
        for entries in _entry_lists(value):
            items = rows_to_items(entries, base_url, page_html)
            if len(items) >= 2:
                found.append((label, items))
    for items in _ld_lists(lds, base_url):
        found.append(("json-ld", items))
    return found


def json_candidates(data: Any, base_url: str, label: str) -> list[tuple[str, list[dict[str, Any]]]]:
    """Entry lists in a JSON answer (a data call the page made)."""
    out = []
    for entries in _entry_lists(data):
        items = rows_to_items(entries, base_url)
        if len(items) >= 2:
            out.append((label, items))
    return out
