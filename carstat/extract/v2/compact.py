"""A page made small enough for a model to read: tags, the attributes a selector needs, short texts.

Scripts, styles, SVG, iframes, navigation and footers are dropped; wrappers without attributes or text are
collapsed; texts are cut to 120 characters, links to 160. When the result is still over the budget, only the
regions holding the page's repeated groups are kept (the listing is almost always one of them).
"""

from __future__ import annotations

import re
from html import escape
from typing import Any

from lxml import etree
from lxml import html as lxml_html

from carstat.extract.items import _groups, decode_html

_DROP = ("script", "style", "noscript", "template", "svg", "iframe", "head", "link", "meta", "nav", "footer")
_KEEP_ATTRS = ("id", "class", "href", "alt", "data-testid", "data-test", "data-qa", "itemprop", "itemtype", "title")
_INLINE = {"a", "img", "h1", "h2", "h3", "h4", "h5", "h6", "li", "article", "section", "ul", "ol", "table", "tr"}
_WS = re.compile(r"\s+")


def _attrs(el: Any) -> str:
    out = []
    for k in _KEEP_ATTRS:
        v = el.get(k)
        if not v:
            continue
        v = _WS.sub(" ", v).strip()
        if k == "class":
            v = " ".join(v.split()[:4])
        out.append(f'{k}="{escape(v[:160], quote=True)}"')
    return (" " + " ".join(out)) if out else ""


def _render(el: Any, out: list[str], budget: list[int]) -> None:
    if budget[0] <= 0 or not isinstance(el.tag, str):
        return
    attrs = _attrs(el)
    text = _WS.sub(" ", el.text or "").strip()[:120]
    kids = [k for k in el if isinstance(k.tag, str)]
    keep_tag = bool(attrs) or el.tag in _INLINE
    if keep_tag:
        if el.tag == "img":
            out.append(f"<img{attrs}>")
            budget[0] -= len(out[-1])
            return
        out.append(f"<{el.tag}{attrs}>{escape(text)}")
    elif text:
        out.append(escape(text))
    budget[0] -= len(out[-1]) if out and (keep_tag or text) else 0
    for k in kids:
        _render(k, out, budget)
        tail = _WS.sub(" ", k.tail or "").strip()[:80]
        if tail:
            out.append(escape(tail))
            budget[0] -= len(tail)
    if keep_tag:
        out.append(f"</{el.tag}>")


def _doc(page_html: str | bytes) -> Any:
    try:
        doc = lxml_html.fromstring(decode_html(page_html))
    except (ValueError, etree.ParserError):
        return None
    for bad in doc.xpath("|".join(f"//{t}" for t in _DROP)):
        bad.drop_tree()
    return doc


def compact(page_html: str | bytes, max_chars: int = 60_000) -> str:
    doc = _doc(page_html)
    if doc is None:
        return ""
    body = doc.find(".//body")
    root = body if body is not None else doc
    out: list[str] = []
    _render(root, out, [max_chars * 10])
    text = "".join(out)
    if len(text) <= max_chars:
        return text
    # too big: the regions around the page's repeated groups, best first, until the budget is spent
    parts: list[str] = []
    used = 0
    seen: set[Any] = set()
    for _score, members in _groups(doc)[:8]:
        region = members[0].getparent()
        if region in seen or any(a in seen for a in region.iterancestors()):
            continue
        seen.add(region)
        chunk: list[str] = []
        _render(region, chunk, [max_chars - used])
        piece = "".join(chunk)
        parts.append(f"<!-- region {doc.getroottree().getpath(region)} -->\n{piece}")
        used += len(piece)
        if used >= max_chars:
            break
    return "\n".join(parts)[:max_chars] if parts else text[:max_chars]
