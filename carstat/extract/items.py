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
from urllib.parse import urljoin, urlsplit

from lxml import etree
from lxml import html as lxml_html

MIN_ITEMS = 3
MAX_ITEMS = 200
# no "form": many listings sit inside one (compare / mark checkboxes on every entry)
_SKIP_ANCESTORS = {"nav", "header", "footer", "aside", "select", "noscript"}
# a class/id token that names page chrome: "nav", "main-menu", "footer-links", "breadcrumbs" (not "[&_tab]:x")
_SKIP_HINT = re.compile(
    r"(?:^|\s)(?:[a-z0-9]+[-_])?(?:nav|navbar|navigation|menu|breadcrumbs?|footer|header|pagination|pager|tabs?|"
    r"social|share|cookies?)(?:[-_][a-z0-9-]+)?(?=\s|$)",
    re.I,
)
_DROP = ("script", "style", "noscript", "template", "svg")
_WS = re.compile(r"\s+")
_CHARSET = re.compile(rb"""<meta[^>]+charset=["']?([\w-]+)""", re.I)
_XML_DECL = re.compile(r"^\s*<\?xml[^>]*\?>")
_CUR = r"(?:[$€£¥₹₽]|\b(?:USD|EUR|GBP|BGN|CHF|JPY|CAD|AUD|PLN|RON|SEK|NOK|DKK|CZK|HUF|TRY|RUB|INR|CNY)\b)"
# 29,950 / 29.950 / 29 950 / 1'250.50 / 75 — groups of three only, so "29,950 1 06" stops at 29,950
_NUM = r"(?:\d{1,3}(?:[.,' \u00a0\u202f]\d{3})+(?:[.,]\d{1,2})?(?!\d)|\d+(?:[.,]\d{1,2})?(?!\d))"
# symbol/code first ("$ 1,250", "EUR 75") is the safer read; number first ("75 €") as a fallback
_LOCAL_CUR = r"(?:лв\.?|zł|z\u0142|Kč|kr\.?|lei|Ft|₺|₴|\u0440\u0443\u0431\.?|\u0433\u0440\u043d\.?)"
_PRICES = (re.compile(rf"{_CUR}\s?{_NUM}"), re.compile(rf"(?<![\w.,-]){_NUM}\s?(?:{_CUR}|{_LOCAL_CUR})"))
_LABEL = re.compile(r"^\s*([^\W\d_][\w .#/()-]{0,40}?)\s*:\s*(\S.{0,200}?)\s*$", re.S)


_TRACK = re.compile(r"track|testid|test-id|position|index|impression|analytics|gtm|ga-|event|source|orientation", re.I)


def _text(el: Any) -> str:
    return _WS.sub(" ", " ".join(el.itertext())).strip()


def _key(label: str) -> str:
    k = re.sub(r"[^\w]+", "_", label.strip().lower()).strip("_")
    return k[:40] or "field"


def _sig(el: Any) -> tuple[str, str]:
    cls = " ".join(sorted((el.get("class") or "").split())[:2])
    return el.tag, cls


def _skipped(el: Any) -> bool:
    for depth, a in enumerate(el.iterancestors()):
        if depth > 8:  # a page-level wrapper class ("has-header") says nothing about the list
            break
        if a.tag in _SKIP_ANCESTORS:
            return True
        hint = f"{a.get('id') or ''} {a.get('class') or ''} {a.get('role') or ''}"
        if _SKIP_HINT.search(hint):
            return True
    return False


_INTERNAL = re.compile(r"(?:^|/)(?:api|graphql|_[^/]*)(?:/|$)", re.I)  # a data endpoint, not a page to open


def _links(el: Any) -> list[Any]:
    return [
        a
        for a in el.iter("a")
        if (a.get("href") or "").strip()
        and not a.get("href").startswith(("#", "javascript:", "mailto:", "tel:"))
        and not _INTERNAL.search(urlsplit(a.get("href").strip()).path)
    ]


def _entry_id(el: Any) -> str | None:
    v = el.get("data-guid") or el.get("data-id") or el.get("id")
    return v or None


def _groups(doc: Any) -> list[tuple[float, list[Any]]]:
    """Repeated sibling groups that look like entries, best first (score, members)."""
    found: list[tuple[float, list[Any]]] = []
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
            # an entry opens by its link, or by script from its own id (data-guid / data-id, unique per entry)
            ids = [_entry_id(m) for m in members]
            unique = {i for i in ids if i and ids.count(i) == 1}
            opened = [m for m, i in zip(members, ids, strict=True) if _links(m) or i in unique]
            if len(opened) < max(MIN_ITEMS, len(members) * 0.6):
                continue
            lens = [len(_text(m)) for m in members]
            med = median(lens)
            if med < 15:
                continue
            # many items with substantial text wins; nested richness (images, several fields) breaks ties
            richness = median([len(list(m.iter())) for m in members])
            score = len(members) ** 1.5 * min(med, 300) * (1 + min(richness, 40) / 40)
            found.append((score, members))
    found.sort(key=lambda sm: -sm[0])
    return found


def _best_group(doc: Any) -> list[Any]:
    groups = _groups(doc)
    return groups[0][1] if groups else []


_ICON = re.compile(r"\.svg(?:$|\?)|icon|logo|sprite|badge|flag|spacer|pixel|blank\.", re.I)


def _image(el: Any, base: str) -> str | None:
    """The entry's photo: skips icons, logos, badges and SVGs (a 'TOP' ribbon is not the picture)."""
    fallback = None
    for img in el.iter("img"):
        src = img.get("data-src") or img.get("data-original") or img.get("data-lazy-src") or img.get("src")
        if (not src or src.startswith("data:")) and img.get("srcset"):
            src = img.get("srcset").split(",")[0].split()[0]
        if not src or src.startswith("data:"):
            continue
        url = str(urljoin(base, str(src).strip()))
        if _ICON.search(url) or _ICON.search(img.get("class") or ""):
            fallback = fallback or url
            continue
        return url
    return fallback


def _pairs(el: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for dl in el.iter("dl"):
        for dt in dl.iter("dt"):
            dd = dt.getnext()
            if dd is not None and dd.tag == "dd":
                out.setdefault(_key(_text(dt)), _text(dd))
    for node in el.iter():  # fields the page names itself: data-parameter="year", itemprop="price", ...
        if not isinstance(node.tag, str):
            continue
        name = node.get("data-parameter") or node.get("data-field") or node.get("data-name") or node.get("itemprop")
        if name and len(node) <= 3 and (v := _text(node) or node.get("content") or ""):
            out.setdefault(_key(name), v[:200])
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


_PRICE_CLASS = re.compile(r"(?:^|[\s_-])price(?:$|[\s_-])", re.I)


def _price_in(text: str) -> str | None:
    for rx in _PRICES:
        if m := rx.search(text):
            return m.group(0).strip()
    return None


def _price_texts(el: Any) -> list[str]:
    """Texts of the entry's elements whose class or itemprop names the price (class="price", "ad-price")."""
    return [
        _text(n)
        for n in el.iter()
        if isinstance(n.tag, str)
        and (_PRICE_CLASS.search(n.get("class") or "") or (n.get("itemprop") or "").lower() == "price")
    ]


_META_ONLY = re.compile(r"^[\d\s.,:/\-\u2013|]+$")  # "15.12.26", "12:40", "3 / 12": a date or counter, not a title


def _money_label(t: str) -> bool:
    """A short text that is a price with its note ("€ 127", "$25,446 Excl. Govt. Charges"), not a name."""
    return _price_in(t) is not None and len(t.split()) <= 5


def _titled(t: str | None) -> bool:
    return bool(t) and not _META_ONLY.match(t or "") and not _money_label(t or "")


is_title = _titled
INTERNAL_PATH = _INTERNAL


def _fix_titles(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A text most entries share word for word ("Excl. Govt. Charges", "Sponsored") is a label, not each
    entry's name: those entries take their next candidate text."""
    counts: dict[str, int] = defaultdict(int)
    for i in items:
        if i.get("title"):
            counts[i["title"]] += 1
    labels = {t for t, n in counts.items() if n >= 3 and n * 5 >= len(items)}
    out = []
    for i in items:
        alts = i.pop("_alts", [])
        if i.get("title") in labels or (i.get("title") and not _titled(i["title"])):
            better = next((a for a in alts if a not in labels and _titled(a)), None)
            if better:
                i["title"] = better
            else:
                i.pop("title", None)
        out.append(i)
    return out


def _item(el: Any, base: str) -> dict[str, Any]:
    links = _links(el)
    # the entry's own link is the one it repeats (photo, title, "more details"); a seller or shop link
    # inside the entry appears less often
    counts: dict[str, int] = defaultdict(int)
    for x in links:
        counts[x.get("href").strip()] += 1
    main = max(counts, key=lambda h: (counts[h], -list(counts).index(h))) if counts else None
    repeated = main is not None and counts[main] > 1
    title = None
    url = None
    js_link = False
    for h in el.iter("h1", "h2", "h3", "h4", "h5", "h6"):
        t = _text(h)
        if _titled(t):
            title = t
            a = h if h.tag == "a" else next(iter(_links(h)), None)
            if a is None:
                a = next((x for x in h.iterancestors() if x.tag == "a"), None)
            if a is not None and a.get("href"):
                url = a.get("href")
            elif a is not None:
                js_link = True  # the title opens the entry by script: other links are not the entry
            break
    if title is None and links:
        own = [x for x in links if x.get("href").strip() == main] if repeated else links
        texts = [t for t in (_text(x) for x in own) if _titled(t)]
        if repeated and texts:
            title = texts[0]  # a "more details" link to the same place usually comes after the title
        else:
            a = max(links, key=lambda x: (_titled(_text(x)), len(_text(x))))
            title, url = _text(a) or None, a.get("href")
        if title is None:
            title = next((i.get("alt") for x in own for i in x.iter("img") if i.get("alt")), None)
    if title is None:
        img = next(el.iter("img"), None)
        title = (img.get("alt") or None) if img is not None else None
    if url is None and links and not js_link:
        url = main if repeated else links[0].get("href")
    text = _text(el)
    item: dict[str, Any] = {"title": title, "url": urljoin(base, url.strip()) if url else None}
    alts = [_text(h) for h in el.iter("h1", "h2", "h3", "h4", "h5", "h6")]
    alts += sorted((_text(x) for x in links), key=len, reverse=True)
    alts += [i.get("alt") or "" for i in el.iter("img")]
    item["_alts"] = [a for a in dict.fromkeys(alts) if a and a != title]
    for p in el.iter("p"):
        d = _text(p)
        if d and d != title and len(d) > 3:
            item["description"] = d[:300]
            break
    if img := _image(el, base):
        item["image"] = img
    # the element the page marks as the price first ("193 000 € 78 кв.м" in free text reads as "€ 78")
    for src in [*_price_texts(el), text]:
        if price := _price_in(src):
            item["price"] = price
            break
    for k, v in _pairs(el).items():
        if k not in item and v:
            item[k] = v
    # the entry's own data-* attributes (data-price="29950", data-first-registration="07-2018") when they
    # repeat what the entry shows (29,950 / 07/2018): that keeps the content and drops tracking values
    digits = re.sub(r"\D", "", text)
    low = text.lower()
    for k, v in el.attrib.items():
        if not k.startswith("data-") or not v or len(v) > 80 or _TRACK.search(k):
            continue
        vd = re.sub(r"\D", "", v)
        if (len(vd) >= 2 and len(vd) * 2 >= len(v) and vd in digits) or (not vd and len(v) >= 3 and v.lower() in low):
            item.setdefault(_key(k[5:]), v)
    if not item.get("url"):
        item.setdefault("id", _entry_id(el))
    item["text"] = text[:500]
    return {k: v for k, v in item.items() if v not in (None, "", [])}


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


def extract_item_groups(page_html: str | bytes, base_url: str, limit: int = 6) -> list[list[dict[str, Any]]]:
    """The page's other candidate lists of entries, best scored first: when the biggest repeated group is
    not the one asked for (a list of 165 filter options beside 20 results), a caller picks by content."""
    page_html = decode_html(page_html)
    try:
        doc = lxml_html.fromstring(page_html)
    except (ValueError, etree.ParserError):
        return []
    for bad in doc.xpath("|".join(f"//{t}" for t in _DROP)):
        bad.drop_tree()
    out: list[list[dict[str, Any]]] = []
    seen: set[str] = set()
    tree = doc.getroottree()
    for _score, members in _groups(doc):
        where = tree.getpath(members[0].getparent())
        if where in seen:
            continue
        seen.add(where)
        cards = [
            c for c in _fix_titles([_item(m, base_url) for m in members[:MAX_ITEMS]]) if c.get("title") or c.get("url")
        ]
        cards = _same_site(cards, base_url)
        if len(cards) >= MIN_ITEMS:
            out.append(_links_by_id(cards, page_html, base_url))
        if len(out) >= limit:
            break
    return out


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
    cards = _fix_titles([_item(m, base_url) for m in group[:MAX_ITEMS]])
    cards = [c for c in cards if c.get("title") or c.get("url")]
    table = _table_items(doc, base_url)
    items = table if len(table) >= len(cards) else cards  # a real table keeps its column names
    items = _same_site(items, base_url)
    from carstat.extract.embedded import embedded_items

    data = embedded_items(page_html, base_url)
    if len(data) >= 2 * max(len(items), MIN_ITEMS - 1):  # the page shows a few, its script data holds all
        items = data
    if len(items) < MIN_ITEMS:
        return []
    return _links_by_id(items, page_html, base_url)


_NOT_PAGE = re.compile(
    r"(?:^|/)(?:api|graphql|fav\w*|watch\w*|save\w*|compare|share|track\w*|login|report|static|cdn|img|images?)(?:/|$)",
    re.I,
)
_QUOTED = re.compile(r"[\"'](https?://[^\"'\s<>]+|/[^\"'\s<>]*)[\"']")
_ASSET = re.compile(r"\.(?:jpe?g|png|webp|gif|svg|avif|js|css|json)(?:$|\?)", re.I)


def _links_by_id(items: list[dict[str, Any]], page_html: str, base_url: str) -> list[dict[str, Any]]:
    """Entries the page opens by script have no link in their HTML, but the page usually names each one's
    address elsewhere (a data script, a JSON blob): find the same-site page address that contains the id."""
    todo = [i for i in items if not i.get("url") and len(str(i.get("id") or "")) >= 6]
    if not todo:
        return items
    text = page_html.replace("\\/", "/").replace("\\u002F", "/").replace("\\u002f", "/")
    here = _site(urlsplit(base_url).hostname)
    cands: set[str] = set()
    for m in _QUOTED.finditer(text):
        try:
            url = urljoin(base_url, m.group(1))
            parts = urlsplit(url)
        except ValueError:
            continue
        if not _ASSET.search(url) and _site(parts.hostname) == here and not _NOT_PAGE.search(parts.path):
            cands.add(url)
    for item in todo:
        ident = str(item["id"])
        best: tuple[tuple[bool, bool, int], str] | None = None
        for url in cands:
            if ident not in url:
                continue
            parts = urlsplit(url)
            rank = (ident in parts.path, not parts.query, len(parts.path))
            if best is None or rank > best[0]:
                best = (rank, url)
        if best:
            item["url"] = best[1]
    return items


def _site(host: str | None) -> str:
    parts = (host or "").lower().removeprefix("www.").split(".")
    return ".".join(parts[-3:] if len(parts) > 2 and len(parts[-2]) <= 3 else parts[-2:])  # co.uk, com.au


def _same_site(items: list[dict[str, Any]], base_url: str) -> list[dict[str, Any]]:
    """Drop entries that lead to another site (a news teaser or ad slot among the listings),
    when most entries stay on this one."""
    here = _site(urlsplit(base_url).hostname)
    on = [i for i in items if not i.get("url") or _site(urlsplit(i["url"]).hostname) == here]
    return on if len(on) * 2 >= len(items) else items
