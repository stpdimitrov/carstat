"""Automatic list extraction: find the repeated "cards" or "rows" on a page and turn each into a record.

No selectors, no site knowledge. A listing (search results, catalog, table, feed) is a run of sibling
elements with the same shape: same tag and classes, each with a link and some text. We score every
such sibling group and keep the best one, then read each item generically:

  title  first heading, else the longest link text, else an image alt
  url    the link around the title, else the first real link (absolute)
  image  first <img> (src / data-src / srcset)
  price  first money-looking text (symbol or ISO code next to a number)
  description  first paragraph that isn't the title
  "Label: value" pairs and <dt>/<dd>, <th>/<td> pairs -> their own fields (snake_case keys)
  text   all item text, trimmed (kept for search / an LLM pass)

Tables: data rows of the biggest table become items, with header cells as field names.
"""

from __future__ import annotations

import re
from collections import defaultdict
from statistics import median
from typing import Any
from urllib.parse import urljoin

from lxml import etree
from lxml import html as lxml_html

MIN_ITEMS = 3
MAX_ITEMS = 200
# no "form": many listings sit inside one (compare / mark checkboxes on every entry)
_SKIP_ANCESTORS = {"nav", "header", "footer", "aside", "select", "noscript"}
_SKIP_HINT = re.compile(r"\b(?:nav|menu|breadcrumb|footer|header|pagination|pager|tabs?|social|share|cookie)\b", re.I)
_DROP = ("script", "style", "noscript", "template", "svg")
_WS = re.compile(r"\s+")
_CHARSET = re.compile(rb"""<meta[^>]+charset=["']?([\w-]+)""", re.I)
_XML_DECL = re.compile(r"^\s*<\?xml[^>]*\?>")
_CUR = r"(?:[$€£¥₹₽]|\b(?:USD|EUR|GBP|BGN|CHF|JPY|CAD|AUD|PLN|RON|SEK|NOK|DKK|CZK|HUF|TRY|RUB|INR|CNY)\b)"
_NUM = r"\d(?:[\d.,' ]*\d)?"
# symbol/code first ("$ 1,250", "EUR 75") is the safer read; number first ("75 €") as a fallback
_PRICES = (re.compile(rf"{_CUR}\s?{_NUM}"), re.compile(rf"(?<![\w.,-]){_NUM}\s?(?:{_CUR}|лв\.?)"))
_LABEL = re.compile(r"^\s*([^\W\d_][\w .#/()-]{0,40}?)\s*:\s*(\S.{0,200}?)\s*$", re.S)


def _text(el: Any) -> str:
    return _WS.sub(" ", " ".join(el.itertext())).strip()


def _key(label: str) -> str:
    k = re.sub(r"[^\w]+", "_", label.strip().lower()).strip("_")
    return k[:40] or "field"


def _sig(el: Any) -> tuple[str, str]:
    cls = " ".join(sorted((el.get("class") or "").split())[:2])
    return el.tag, cls


def _skipped(el: Any) -> bool:
    for a in el.iterancestors():
        if a.tag in _SKIP_ANCESTORS:
            return True
        hint = f"{a.get('id') or ''} {a.get('class') or ''} {a.get('role') or ''}"
        if _SKIP_HINT.search(hint):
            return True
    return False


def _links(el: Any) -> list[Any]:
    return [
        a
        for a in el.iter("a")
        if (a.get("href") or "").strip() and not a.get("href").startswith(("#", "javascript:", "mailto:", "tel:"))
    ]


def _best_group(doc: Any) -> list[Any]:
    best: tuple[float, list[Any]] = (0.0, [])
    for parent in doc.iter():
        if not isinstance(parent.tag, str):
            continue
        kids = [k for k in parent if isinstance(k.tag, str)]
        if len(kids) < MIN_ITEMS:
            continue
        groups: dict[tuple[str, str], list[Any]] = defaultdict(list)
        for k in kids:
            groups[_sig(k)].append(k)
            for c in set((k.get("class") or "").split()):
                groups[(k.tag, "." + c)].append(k)  # share one class ("item" in "item top" / "item")
        for (tag, _cls), members in groups.items():
            if len(members) < MIN_ITEMS or tag in ("option", "br", "script", "style", "head", "meta", "link"):
                continue
            if _skipped(parent) or _SKIP_HINT.search(f"{parent.get('id') or ''} {parent.get('class') or ''}"):
                continue
            with_link = [m for m in members if _links(m)]
            if len(with_link) < max(MIN_ITEMS, len(members) * 0.6):
                continue
            lens = [len(_text(m)) for m in members]
            med = median(lens)
            if med < 15:
                continue
            # many items with substantial text wins; nested richness (images, several fields) breaks ties
            richness = median([len(list(m.iter())) for m in members])
            score = len(members) * min(med, 400) * (1 + min(richness, 40) / 40)
            if score > best[0]:
                best = (score, members)
    return best[1]


def _image(el: Any, base: str) -> str | None:
    for img in el.iter("img"):
        src = img.get("src") or img.get("data-src") or img.get("data-original") or img.get("data-lazy-src")
        if not src and img.get("srcset"):
            src = img.get("srcset").split(",")[0].split()[0]
        if src and not src.startswith("data:"):
            return str(urljoin(base, str(src).strip()))
    return None


def _pairs(el: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for dl in el.iter("dl"):
        for dt in dl.iter("dt"):
            dd = dt.getnext()
            if dd is not None and dd.tag == "dd":
                out.setdefault(_key(_text(dt)), _text(dd))
    for tr in el.iter("tr"):
        cells = [c for c in tr if c.tag in ("th", "td")]
        if len(cells) == 2:
            out.setdefault(_key(_text(cells[0])), _text(cells[1]))
    for node in el.iter():
        if not isinstance(node.tag, str) or node.tag in ("a", "script", "style"):
            continue
        # leaf-ish blocks: "Label: value" written in one element
        if len(node) > 3:
            continue
        m = _LABEL.match(_text(node))
        if m and any(isinstance(c.tag, str) and _LABEL.match(_text(c)) for c in node):
            continue  # the pair lives in a child: read it there, not glued to its siblings
        if m and len(m.group(1)) <= 40:
            out.setdefault(_key(m.group(1)), m.group(2).strip())
    return out


def _item(el: Any, base: str) -> dict[str, Any]:
    links = _links(el)
    title = None
    url = None
    for h in el.iter("h1", "h2", "h3", "h4", "h5", "h6"):
        t = _text(h)
        if t:
            title = t
            a = h if h.tag == "a" else next(iter(_links(h)), None)
            if a is None:
                a = next((x for x in h.iterancestors() if x.tag == "a"), None)
            if a is not None and a.get("href"):
                url = a.get("href")
            break
    if title is None and links:
        a = max(links, key=lambda x: len(_text(x)))
        title, url = _text(a) or None, a.get("href")
    if title is None:
        img = next(el.iter("img"), None)
        title = (img.get("alt") or None) if img is not None else None
    if url is None and links:
        url = links[0].get("href")
    text = _text(el)
    item: dict[str, Any] = {"title": title, "url": urljoin(base, url.strip()) if url else None}
    for p in el.iter("p"):
        d = _text(p)
        if d and d != title and len(d) > 3:
            item["description"] = d[:300]
            break
    if img := _image(el, base):
        item["image"] = img
    for rx in _PRICES:
        if m := rx.search(text):
            item["price"] = m.group(0).strip()
            break
    for k, v in _pairs(el).items():
        if k not in item and v:
            item[k] = v
    item["text"] = text[:500]
    return {k: v for k, v in item.items() if v not in (None, "")}


def _table_items(doc: Any, base: str) -> list[dict[str, Any]]:
    best: list[dict[str, Any]] = []
    for table in doc.iter("table"):
        if _skipped(table):
            continue
        rows = [r for r in table.iter("tr")]
        if len(rows) < MIN_ITEMS + 1:
            continue
        head = [_key(_text(c)) for c in rows[0] if c.tag in ("th", "td")]
        if len(head) < 2 or len(set(head)) < len(head):
            continue
        items = []
        for r in rows[1:]:
            cells = [c for c in r if c.tag in ("th", "td")]
            if len(cells) != len(head):
                continue
            it: dict[str, Any] = {h: _text(c) for h, c in zip(head, cells, strict=True) if _text(c)}
            links = _links(r)
            if links:
                it.setdefault("url", urljoin(base, links[0].get("href").strip()))
                it.setdefault("title", _text(links[0]) or None)
            items.append({k: v for k, v in it.items() if v})
        if len(items) > len(best):
            best = items
    return best


def decode_html(page: str | bytes) -> str:
    """Bytes -> text by the page's meta charset (lxml would assume latin-1), without an XML declaration."""
    if isinstance(page, str):
        return page
    m = _CHARSET.search(page[:4096])
    enc = m.group(1).decode("ascii", "ignore") if m else "utf-8"
    try:
        text = page.decode(enc, "replace")
    except LookupError:
        text = page.decode("utf-8", "replace")
    return _XML_DECL.sub("", text, count=1)


def extract_items(page_html: str | bytes, base_url: str) -> list[dict[str, Any]]:
    """Repeated items on a page ([] when the page isn't a list)."""
    page_html = decode_html(page_html)
    try:
        doc = lxml_html.fromstring(page_html)
    except (ValueError, etree.ParserError):
        return []
    for bad in doc.xpath("|".join(f"//{t}" for t in _DROP)):
        bad.drop_tree()
    group = _best_group(doc)
    cards = [_item(m, base_url) for m in group[:MAX_ITEMS]]
    cards = [c for c in cards if c.get("title") or c.get("url")]
    table = _table_items(doc, base_url)
    items = table if len(table) >= len(cards) else cards  # a real table keeps its column names
    return items if len(items) >= MIN_ITEMS else []
