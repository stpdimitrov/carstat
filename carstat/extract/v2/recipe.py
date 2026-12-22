"""A site's listing recipe: CSS selectors Claude wrote once, run without it on every later page.

{"card": "article.listing", "title": "h2", "url": "a.title-link", "price": ".price", "fields": [{"name", "css"}]}
Field selectors are relative to the card; "" means the card itself. The url field reads href from the
selected element, its first <a> descendant, or its nearest <a> ancestor.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urljoin

from lxml import etree
from lxml import html as lxml_html
from lxml.cssselect import CSSSelector
from pydantic import BaseModel, Field

from carstat.extract.items import _image, _text, decode_html

FIELDS = ("title", "url", "price", "date", "location")


class Recipe(BaseModel):
    card: str
    title: str
    url: str
    price: str | None = None
    date: str | None = None
    location: str | None = None
    fields: list[dict[str, str]] = Field(default_factory=list)  # [{"name": ..., "css": ...}]


def _select(el: Any, css: str) -> list[Any]:
    if css.strip() in ("", ":scope", "&"):
        return [el]
    try:
        return list(CSSSelector(css)(el))
    except Exception:  # an invalid selector the model wrote
        return []


def _href(el: Any) -> str | None:
    if el.tag == "a" and el.get("href"):
        return str(el.get("href"))
    a = next((x for x in el.iter("a") if x.get("href")), None)
    if a is None:
        a = next((x for x in el.iterancestors() if x.tag == "a" and x.get("href")), None)
    return str(a.get("href")) if a is not None else None


def apply(recipe: Recipe | dict[str, Any], page_html: str | bytes, base_url: str) -> list[dict[str, Any]]:
    r = recipe if isinstance(recipe, Recipe) else Recipe.model_validate(recipe)
    try:
        doc = lxml_html.fromstring(decode_html(page_html))
    except (ValueError, etree.ParserError):
        return []
    for bad in doc.xpath("//script|//style|//template"):
        bad.drop_tree()
    cards = _select(doc, r.card)
    out: list[dict[str, Any]] = []
    for card in cards[:300]:
        item: dict[str, Any] = {}
        for name in FIELDS:
            css = getattr(r, name)
            if css is None:
                continue
            hits = _select(card, css)
            if not hits:
                continue
            if name == "url":
                href = _href(hits[0])
                if href and not href.startswith(("#", "javascript:")):
                    item["url"] = urljoin(base_url, href.strip())
            else:
                t = _text(hits[0]) or (hits[0].get("alt") or hits[0].get("title") or "")
                if t:
                    item[name] = t[:300]
        for f in r.fields:
            label, sel = f.get("name"), f.get("css")
            if label and sel and label not in item and (found := _select(card, sel)) and (t := _text(found[0])):
                item[re.sub(r"[^\w]+", "_", label.lower()).strip("_")[:40] or "field"] = t[:200]
        if img := _image(card, base_url):
            item["image"] = img
        item["text"] = re.sub(r"\s+", " ", _text(card))[:500]
        if item.get("title") or item.get("url"):
            out.append(item)
    return out
