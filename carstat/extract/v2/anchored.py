"""Entries found from their links, not from the layout.

A listing page links each of its records by an address that names one record (an id: /details/...-26444248/,
/AeuhXSpdUyg/). The most common shape of those addresses on the page (/cars/details/*) is the listing's;
each distinct record address is one entry, its card is the largest element around its links that holds no
other record's link, and its name is the card's heading or the record's own link text. This reads pages
whose card layout fools the group heuristics (a price in the heading, a modal link repeated per card).
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any
from urllib.parse import urljoin, urlsplit

from lxml import etree
from lxml import html as lxml_html

from carstat.extract.items import INTERNAL_PATH, _image, _price_in, _text, decode_html, is_title
from carstat.extract.v2.structured import _same_site
from carstat.extract.v2.validate import has_entry_id

MIN_RECORDS = 4


def shape(url: str) -> str:
    """/cars/details/2021-toyota/OAG-AD-1/ -> cars/details: the section its records live under."""
    segs = [s for s in urlsplit(url).path.split("/") if s]
    return "/".join(segs[:2]) if len(segs) > 2 else (segs[0] if segs else "")


def record_shape(page: str, base_url: str) -> tuple[str | None, int]:
    """The most common shape of same-site record addresses on the page, and how many records use it."""
    try:
        doc = lxml_html.fromstring(page)
    except (ValueError, etree.ParserError):
        return None, 0
    host = urlsplit(base_url).hostname
    seen: dict[str, str] = {}
    for a in doc.iter("a"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:")):
            continue
        url = urljoin(base_url, href)
        parts = urlsplit(url)
        if not _same_site(parts.hostname, host) or INTERNAL_PATH.search(parts.path) or not has_entry_id(url):
            continue
        seen.setdefault(parts.path, shape(url))
    counts = Counter(seen.values())
    if not counts:
        return None, 0
    top, n = counts.most_common(1)[0]
    return top, n


_WORD = re.compile(r"[^\W_]{2,}")


def _words(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text)}


def _slug_named(card: Any, href: str, section: str) -> str | None:
    """The card's text that its own address spells (/2021-toyota-corolla-zr-auto/ -> "2021 Toyota Corolla
    ZR Auto"): most sites put the record's name in its address. The shortest text covering most of it."""
    path = urlsplit(href).path
    for s in section.split("/"):
        path = path.replace(s, " ", 1)
    slug = {w for w in _words(path.replace("-", " ").replace("_", " ")) if not has_entry_id("/" + w)}
    if len(slug) < 2:
        return None
    best: tuple[float, int, str] | None = None
    for el in card.iter():
        if not isinstance(el.tag, str) or el.tag in ("script", "style"):
            continue
        t = _text(el)
        if not t or len(t) > 160 or not is_title(t):
            continue
        w = _words(t)
        cover = len(w & slug) / len(slug)
        if cover < 0.5 or len(w - slug) > max(4, len(w)):
            continue
        key = (cover, -len(t), t)
        if best is None or key[:2] > best[:2]:
            best = key
    if best is None:
        return None
    words = best[2].split()
    while len(words) > 2 and len(words[-1]) == 1 and words[-1].lower() not in slug:
        words.pop()  # an icon's letter glued to the name ("... ZR Auto F")
    return " ".join(words)


def anchored_items(page_html: str | bytes, base_url: str) -> list[dict[str, Any]]:
    page = decode_html(page_html)
    top, n = record_shape(page, base_url)
    if top is None or n < MIN_RECORDS:
        return []
    doc = lxml_html.fromstring(page)
    for bad in doc.xpath("//script|//style|//noscript|//template|//svg"):
        bad.drop_tree()
    host = urlsplit(base_url).hostname
    by_record: dict[str, list[Any]] = {}
    for a in doc.iter("a"):
        href = (a.get("href") or "").strip()
        if not href:
            continue
        url = urljoin(base_url, href)
        parts = urlsplit(url)
        if _same_site(parts.hostname, host) and shape(url) == top and has_entry_id(url):
            by_record.setdefault(parts.path, []).append(a)
    owner: dict[Any, str] = {}  # element -> the one record whose links it holds ("" = several)
    for path, anchors in by_record.items():
        for a in anchors:
            for el in [a, *a.iterancestors()]:
                prev = owner.get(el)
                if prev is None:
                    owner[el] = path
                elif prev != path:
                    owner[el] = ""
    items: list[dict[str, Any]] = []
    groups: dict[Any, list[dict[str, Any]]] = {}
    for path, anchors in by_record.items():
        card = anchors[0]
        for el in anchors[0].iterancestors():
            if owner.get(el) != path:
                break
            card = el
        title = _slug_named(card, anchors[0].get("href") or "", top)
        if title is None:
            title = next(
                (t for h in card.iter("h1", "h2", "h3", "h4", "h5", "h6") if (t := _text(h)) and is_title(t)), None
            )
        if title is None:
            texts = sorted((_text(a) for a in anchors), key=len, reverse=True)
            title = next((t for t in texts if t and is_title(t) and any(c.isalpha() for c in t)), None)
        if title is None:
            title = next((i.get("alt") for a in anchors for i in a.iter("img") if i.get("alt")), None)
        text = re.sub(r"\s+", " ", _text(card))
        item: dict[str, Any] = {"title": title, "url": urljoin(base_url, anchors[0].get("href").strip())}
        if price := _price_in(text):
            item["price"] = price
        if img := _image(card, base_url):
            item["image"] = img
        item["text"] = text[:500]
        groups.setdefault(card.getparent(), []).append({k: v for k, v in item.items() if v})
    # the listing is the biggest run of sibling cards; records linked elsewhere (a "similar" strip, a
    # carousel of promoted ones) sit under other parents
    if groups:
        items = max(groups.values(), key=len)
    return items
