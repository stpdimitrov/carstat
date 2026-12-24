"""A page described for someone writing a recipe: where its data is, the site's count, name lists, links, forms.

Plain code finds the candidates; the model only chooses among them. Everything here is text from a web page: it is
shown to the model as data and never followed.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections import Counter
from collections.abc import Iterator
from itertools import combinations
from typing import Any
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

from lxml import etree
from lxml import html as lxml_html

from carstat.recipes.model import Source, ld_blocks, norm, number, spellings, unpack

MIN_ROWS = 5
_COUNT_KEY = re.compile(r"total|count|hits|results|found|num|size", re.I)
_LABEL = ("label", "name", "text", "title", "displayName", "description")
_ID = ("id", "value", "key", "slug", "code", "seo_name", "seoName", "url", "slugName")
_NOISE = re.compile(r"image|img|photo|media|picture|thumb|logo|icon|gallery|video|tracking", re.I)
_SCRIPT = re.compile(r"<script([^>]*)>(.*?)</script>", re.I | re.S)
_ASSIGN = re.compile(
    r"(?<![\w.$])((?:window\.|self\.)?[A-Za-z_$][\w$.]{2,60})\s*=\s*(JSON\.parse\(\s*(?=\")|(?=[{\[]))"
)


def sources(body: bytes) -> Iterator[tuple[Source, Any]]:
    """Every block of data the page carries, with the Source that finds it again."""
    for source, data in _sources(body):
        yield source, unpack(data)


def _sources(body: bytes) -> Iterator[tuple[Source, Any]]:
    text = body.decode("utf-8", "replace")
    if text.lstrip()[:1] in "{[":
        with contextlib.suppress(ValueError):
            yield Source(kind="json"), json.loads(text)
        return
    for attrs, code in _SCRIPT.findall(text):
        sid = re.search(r"""\bid=["']([^"']+)""", attrs)
        if sid and code.lstrip()[:1] in ("{", "["):
            try:
                yield Source(kind="script", name=sid.group(1)), json.loads(code)
                continue
            except ValueError:
                pass
        for m in _ASSIGN.finditer(code):
            if len(code) - m.end() < 500:
                continue
            try:
                value = json.JSONDecoder().raw_decode(code, m.end())[0]
                data = json.loads(value) if m.group(2) else value
            except (ValueError, TypeError):
                continue
            if isinstance(data, dict | list) and data:
                yield Source(kind="assigned", name=m.group(1)), data
    if blocks := ld_blocks(text):
        yield Source(kind="jsonld"), blocks


def _step(key: str) -> str:
    return "*" if key[:1].isdigit() or "." in key else key  # positions and generated keys change between pages


def walk(data: Any, path: str = "", depth: int = 0) -> Iterator[tuple[str, Any]]:
    if depth > 12:
        return
    yield path, data
    children = data.items() if isinstance(data, dict) else enumerate(data[:40]) if isinstance(data, list) else ()
    if isinstance(data, list) and len(data) >= MIN_ROWS and isinstance(data[0], dict) and depth:
        children = ()  # entries: their insides are shown as fields
    for k, v in children:
        if isinstance(v, dict | list) or _COUNT_KEY.search(str(k)):
            yield from walk(v, f"{path}.{_step(str(k))}" if path else _step(str(k)), depth + 1)


def flat(row: Any, path: str = "", depth: int = 0) -> Iterator[tuple[str, Any]]:
    if isinstance(row, dict) and depth < 5:
        for k, v in row.items():
            if not _NOISE.search(str(k)):
                yield from flat(v, f"{path}.{k}" if path else str(k), depth + 1)
    elif isinstance(row, list) and depth < 5 and (key := _named_by(row)):
        for v in row[:40]:  # [{"key": "year", "value": ..}, ..]: by name, since positions differ between entries
            yield from flat(v, f"{path}.[{key}={v[key]}]", depth + 1)
    elif isinstance(row, list) and depth < 5:
        for i, v in enumerate(row[:4]):
            yield from flat(v, f"{path}.{i}", depth + 1)
    elif row not in (None, "", False) and not isinstance(row, dict | list):
        yield path, row


def _named_by(rows: list[Any]) -> str | None:
    """The field that names the elements of a list of properties."""
    if len(rows) < 2 or not all(isinstance(r, dict) for r in rows):
        return None
    for key in ("key", "code", "name", "slug", "type"):
        names = [r.get(key) for r in rows]
        if all(isinstance(n, str) and re.fullmatch(r"[\w-]{1,60}", n) for n in names) and len(set(names)) == len(names):
            return key
    return None


def _short(v: Any, n: int = 80) -> str:
    s = " ".join(str(v).split())
    return s if len(s) <= n else s[:n] + "..."


def _mentions(text: str, words: list[str]) -> int:
    said = f" {norm(text)} "
    return sum(any(f" {s} " in said for s in spellings(w)) for w in words)


def _entry_lists(data: Any, words: list[str]) -> list[tuple[float, str, list[Any]]]:
    out = []
    for path, v in walk(data):
        if not (isinstance(v, list) and len(v) >= MIN_ROWS and all(isinstance(x, dict) for x in v)):
            continue
        fields = dict(flat(v[0]))
        if len(fields) < 4:
            continue
        named = sum(_mentions(json.dumps(x, ensure_ascii=False)[:4000], words) > 0 for x in v[:30]) / min(len(v), 30)
        priced = any(re.search(r"price|amount|cost", k, re.I) for k in fields)
        linked = any(re.search(r"url|uri|link|href|slug|id$", k, re.I) for k in fields)
        out.append((named * 3 + priced + linked + min(len(fields), 20) / 20, path, v))
    return sorted(out, key=lambda x: -x[0])[:2]


def _names_in(v: Any) -> tuple[str, str] | None:
    """(label key, id key) of a list of names."""
    if not (isinstance(v, list) and v and isinstance(v[0], dict)):
        return None
    label = next((k for k in _LABEL if isinstance(v[0].get(k), str) and len(v[0][k]) < 60), None)
    ident = next((k for k in _ID if isinstance(v[0].get(k), str | int)), None)
    return (label, ident) if label and ident else None


def _name_lists(data: Any, words: list[str]) -> Iterator[str]:
    """Lists of {id, label} that hold a word asked for: the site's own ids for names, and a make's own list."""
    lists = [(p, v, keys) for p, v in walk_all(data) if (keys := _names_in(v))]
    found: list[str] = []
    ids: list[str] = []
    for path, v, (label, ident) in lists:
        hit = next((x for x in v if isinstance(x, dict) and _is_one(x.get(label), words)), None)
        if len(v) < 8 or hit is None or len(found) >= 3:
            continue
        small = {k: (c if not isinstance(c, list) else _near(c, words)) for k, c in hit.items()}
        found.append(
            f"  names at '{path}' ({len(v)}), for example {_short(json.dumps(small, ensure_ascii=False), 500)}"
        )
        ids.append(str(hit.get(ident)))
    yield from found
    for one in dict.fromkeys(ids):
        for path, v, (label, _ident) in lists:
            if f"={one}]" in path or f"={one}&" in path:
                some = _short(
                    json.dumps([x.get(label) for x in v[:40] if isinstance(x, dict)], ensure_ascii=False), 400
                )
                yield f"  names that belong to '{one}' at '{path}' ({len(v)}): {some}"
                return


def _is_one(label: Any, words: list[str]) -> bool:
    said = norm(label or "")
    return bool(said) and any(said in spellings(w) for w in words)


def _near(children: list[Any], words: list[str]) -> list[Any]:
    hits = [c for c in children if _mentions(json.dumps(c, ensure_ascii=False)[:300], words)]
    return (hits or children)[:3]


def _steps(rows: list[Any]) -> list[str]:
    """How to find each element again: by a value only it has, or by two together; "*" when nothing tells them apart."""
    if len(rows) < 2 or len(rows) > 600 or not all(isinstance(r, dict) for r in rows):
        return ["*"] * len(rows)
    flats = [dict(_marks(r)) for r in rows]
    seen = Counter(kv for f in flats for kv in f.items())
    pairs = Counter(p for f in flats for p in combinations(f.items(), 2))
    out = []
    for f in flats:
        one = next(((kv,) for kv in f.items() if seen[kv] == 1), None)
        two = next((p for p in combinations(f.items(), 2) if pairs[p] == 1), None)
        if picked := one or two:
            # with what kind of element it is (values many share): the same path then works for its siblings, where
            # the telling value alone may fit another kind too
            kind = [kv for kv in f.items() if seen[kv] >= 3 and kv not in picked]
            out.append("[" + "&".join(f"{k}={v}" for k, v in [*kind[:3], *picked]) + "]")
        else:
            out.append("*")
    return out


def _marks(row: dict[str, Any], path: str = "", depth: int = 0) -> Iterator[tuple[str, str]]:
    """Short texts near the top of an element that can name it."""
    for k, v in row.items():
        at = f"{path}/{k}" if path else str(k)
        if isinstance(v, str) and re.fullmatch(r"[\w.-]{1,60}", v) and not str(k).startswith("__") and k != "type":
            yield at, v
        elif isinstance(v, dict) and depth < 2:
            yield from _marks(v, at, depth + 1)
        elif isinstance(v, list) and len(v) <= 2 and v and isinstance(v[0], dict) and depth < 2 and k != "values":
            yield from _marks(v[0], f"{at}/0", depth + 1)


def walk_all(data: Any, path: str = "", depth: int = 0) -> Iterator[tuple[str, Any]]:
    """Like walk, into every list (name lists nest: makes -> models)."""
    if depth > 14:
        return
    yield path, data
    if isinstance(data, dict):
        steps = [(_step(str(k)), v) for k, v in data.items()]
    elif isinstance(data, list) and any(isinstance(v, dict | list) for v in data[:1]):
        steps = list(zip(_steps(data), data, strict=True))
    else:
        return
    for step, v in steps:
        if isinstance(v, dict | list):
            yield from walk_all(v, f"{path}.{step}" if path else step, depth + 1)


def _source_text(source: Source, data: Any, words: list[str]) -> list[str]:
    lines: list[str] = []
    lists = _entry_lists(data, words)
    for _score, path, rows in lists:
        best = max(rows[:10], key=lambda r: _mentions(json.dumps(r, ensure_ascii=False)[:4000], words))
        lines.append(f"  entries at '{path}' ({len(rows)}), one of them:")
        lines += [f"    {k} = {_short(v)}" for k, v in list(flat(best))[:70]]
    if lists:
        rows_n = len(lists[0][2])
        counts = [
            (p, v)
            for p, v in walk(data)
            if isinstance(v, int | str) and not isinstance(v, bool) and p and (number(v) or 0) >= rows_n
            if len(str(v)) < 12
        ]
        lines += [f"  number at '{p}' = {v}" for p, v in list(dict(counts).items())[:12]]
    lines += list(_name_lists(data, words))
    return [f"DATA {source.kind} '{source.name}':", *lines] if lines else []


def _selector(el: Any) -> str:
    if el.get("data-testid"):
        return f'{el.tag}[data-testid="{el.get("data-testid")}"]'
    classes = [c for c in (el.get("class") or "").split() if re.fullmatch(r"[A-Za-z_][\w-]*", c)]
    return str(el.tag) + "".join(f".{c}" for c in classes[:2])


def _outline(el: Any, depth: int = 0) -> Iterator[str]:
    """An element as short lines: tag, class, useful attributes, own text."""
    if depth > 9 or not isinstance(el.tag, str) or el.tag in ("svg", "path", "img", "picture", "source", "style"):
        return
    keep = {k: v for k, v in el.attrib.items() if k in ("href", "title") or (k.startswith("data-") and len(v) < 60)}
    text = _short((el.text or "").strip() or "", 80)
    if text or keep or not depth:
        attrs = "".join(f" {k}={_short(v, 110)!r}" for k, v in list(keep.items())[:6])
        yield f"    {'  ' * depth}{_selector(el)}{attrs}{': ' + text if text else ''}"
    for child in el:
        yield from _outline(child, depth + 1)
        if tail := _short((child.tail or "").strip(), 60):
            yield f"    {'  ' * (depth + 1)}(text) {tail}"


def _cards(doc: Any, words: list[str]) -> list[str]:
    """The repeated elements that hold one entry each, as HTML (sites without data blocks)."""
    groups: dict[str, list[Any]] = {}
    for el in doc.iter("article", "li", "div", "tr", "section", "a"):
        if el.get("class") or el.get("data-testid"):
            groups.setdefault(_selector(el), []).append(el)
    best: tuple[float, str, Any, int] | None = None
    for css, els in groups.items():
        if not 5 <= len(els) <= 200:
            continue
        texts = [" ".join(e.text_content().split()) for e in els]
        size = sorted(map(len, texts))[len(texts) // 2]
        if not 30 <= size <= 2500:
            continue
        linked = sum(e.tag == "a" or e.find(".//a[@href]") is not None for e in els) / len(els)
        named = sum(_mentions(t, words) > 0 for t in texts) / len(els)
        numbers = sum(bool(re.search(r"\d{3}", t)) for t in texts) / len(els)
        score = linked + 2 * named + numbers + min(size, 300) / 300
        if best is None or score > best[0]:
            best = (score, css, max(els, key=lambda e: _mentions(e.text_content(), words)), len(els))
    if best is None or best[0] < 2.5:
        return []
    lines = list(_outline(best[2]))[:45]
    return [f"HTML entries '{best[1]}' ({best[3]}), one of them:", *lines]


def card_of(body: bytes, link: str) -> str:
    """The piece of the page that shows one entry, found by the entry's link: a page's data may leave out what its
    readers see. "" when the page has no such link."""
    try:
        doc = lxml_html.fromstring(body.decode("utf-8", "replace"))
    except (ValueError, etree.ParserError):
        return ""
    for junk in doc.xpath("//script|//style|//noscript"):
        junk.drop_tree()
    path = unquote(urlsplit(link).path).rstrip("/")

    def to(a: Any) -> str:
        return unquote(urlsplit(a.get("href")).path).rstrip("/")

    own = next((a for a in doc.xpath("//a[@href]") if path and to(a) == path), None)
    if own is None:
        return ""
    # as far up as it is still about this entry: the next step holds the same kind of link to another one
    kind, card = path.rpartition("/")[0], own
    while (up := card.getparent()) is not None and up.tag not in ("body", "html"):
        if any(to(a) != path and to(a).rpartition("/")[0] == kind for a in up.xpath(".//a[@href]")):
            break
        card = up
    same = [e for e in doc.iter(card.tag) if _selector(e) == _selector(card)]
    return "\n".join([f"HTML '{_selector(card)}' ({len(same)} on the page):", *list(_outline(card))[:45]])


def _html_counts(doc: Any) -> list[str]:
    out = []
    for el in doc.iter("h1", "h2", "span", "div", "p", "strong", "b", "title"):
        text = " ".join(el.text_content().split()) if len(el) < 4 else ""
        if not 1 <= len(text) <= 90 or not (n := number(text)) or n < 10 or 1900 <= n <= 2100:
            continue
        marks = f"{el.get('class') or ''} {el.get('id') or ''} {el.get('data-testid') or ''}"
        if el.tag in ("h1", "title") or re.search(r"count|total|result|num|hits|found", marks, re.I):
            line = f"  {_selector(el)}: {text}"
            if line not in out:
                out.append(line)
    return ["HTML texts with a number (maybe the count):", *out[:8]] if out else []


def _links(doc: Any, base: str, words: list[str]) -> list[str]:
    site = ".".join((urlsplit(base).hostname or "").split(".")[-2:])
    named: dict[str, tuple[int, str]] = {}
    paging: list[str] = []
    params: Counter[str] = Counter()
    sections: dict[str, str] = {}
    for a in doc.iter("a"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        url = urljoin(base, href).split("#")[0]
        parts = urlsplit(url)
        if not (parts.hostname or "").endswith(site):
            continue
        text = _short(a.text_content(), 50)
        params.update(k for k, _ in parse_qsl(parts.query))
        if n := _mentions(f"{parts.path} {parts.query} {text}", words):
            named.setdefault(url, (n, text))
        if (text in ("2", "3", ">", "»") or a.get("rel") == "next") and url not in paging:
            paging.append(url)
        if len([p for p in parts.path.split("/") if p]) <= 2 and text:
            sections.setdefault(url, text)
    out = [
        f"  {t or '-'} -> {_short(u, 200)}" for u, (n, t) in sorted(named.items(), key=lambda x: (-x[1][0], len(x[0])))
    ]
    lines = ["LINKS naming the words:", *out[:14]] if out else []
    if paging:
        lines += ["NEXT PAGE links:", *(f"  {_short(u, 250)}" for u in paging[:3])]
    if sum(n >= len(words) for n, _t in named.values()) < 5:  # links with one of the words may be about anything
        lines += ["SECTIONS:", *(f"  {t} -> {u}" for u, t in list(sections.items())[:40])]
    if params:
        lines.append("ADDRESS PARAMETERS used in links: " + ", ".join(k for k, _ in params.most_common(30)))
    return lines


def _forms(doc: Any, base: str, words: list[str]) -> list[str]:
    lines = []
    for el in doc.iter("select", "input"):
        name = el.get("name")
        if not name or (el.get("type") or "").lower() in ("submit", "button", "password"):
            continue
        line = f"  {el.tag} {name}"
        if el.tag == "select":
            opts = [(o.get("value") or "", _short(o.text_content(), 40)) for o in el.iter("option")]
            hit = [o for o in opts if _mentions(o[1], words)]
            line += f" ({len(opts)} options, for example {(hit or opts[1:3])[:2]})"
        if line not in lines:
            lines.append(line)
    actions = {f"{(f.get('method') or 'get').lower()} {urljoin(base, f.get('action') or '')}" for f in doc.iter("form")}
    return ["FORM fields:", *(f"  form {a}" for a in sorted(actions)[:4]), *lines[:30]] if lines else []


def describe(body: bytes, url: str, words: list[str], calls: list[str] | None = None, limit: int = 14_000) -> str:
    """What a recipe writer needs to know about one page, at most `limit` characters."""
    lines: list[str] = []
    for source, data in sources(body):
        lines += _source_text(source, data, words)
    try:
        doc = lxml_html.fromstring(body.decode("utf-8", "replace")) if body.lstrip()[:1] == b"<" else None
    except (ValueError, etree.ParserError):
        doc = None
    if doc is not None:
        title = doc.findtext(".//title")
        for junk in doc.xpath("//script|//style|//noscript"):
            junk.drop_tree()
        head = [f"TITLE: {_short(title, 150)}"] if title else []
        page = _links(doc, url, words)
        if not any("entries at" in x for x in lines):
            page = _cards(doc, words) + page
        lines = head + lines + _html_counts(doc) + page + _forms(doc, url, words)
    if calls:
        lines += ["DATA CALLS the page made (JSON lists):", *(f"  {_short(c, 400)}" for c in calls[:8])]
    text = "\n".join(lines)
    return text if len(text) <= limit else text[:limit] + "\n(cut)"


def script_addresses(body: bytes, url: str) -> list[str]:
    text = body.decode("utf-8", "replace")
    found = re.findall(r"""<(?:script|link)[^>]+(?:src|href)=["']([^"']+\.m?js[^"']*)""", text, re.I)
    return list(dict.fromkeys(urljoin(url, u) for u in found))


def grep(texts: list[str], words: str, limit: int = 12) -> list[str]:
    """Places in the site's scripts where one of the words ("a|b", plain text) occurs, with what stands around it."""
    rx = re.compile("|".join(re.escape(w) for w in words.split("|") if len(w) > 2) or r"(?!)", re.I)
    out: list[str] = []
    for text in texts:
        end = -1
        for m in rx.finditer(text):
            if m.start() < end:
                continue
            end = m.end() + 160
            out.append(_short(text[max(0, m.start() - 120) : end], 300))
            if len(out) >= limit:
                return out
    return out
