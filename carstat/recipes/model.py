"""The recipe file (carstat/recipes/sites/<domain>.json) and the pure functions that use it.

A recipe holds the site's own search address, its own ids for names, its range parameters, its paging, where the
entries sit in the page's data and which field is which. Nothing here guesses: a name the recipe doesn't know, or
a range the site can't filter, raises RecipeError instead of running a wider search.
"""

from __future__ import annotations

import json
import re
import unicodedata
from html import unescape
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit

from lxml import etree
from lxml import html as lxml_html
from lxml.cssselect import CSSSelector
from pydantic import BaseModel, ConfigDict, Field

from carstat.discovery.query import Filters

SITES = Path(__file__).parent / "sites"
# groups of names that mean the same, and patterns that do ("3 series", "serie 3"); {} is a short code.
# members: what the models inside such a pattern are called, by the kind of code ("320 gt" is a "3 series")
SPELLINGS = Path(__file__).parent / "spellings.json"
RANGES = ("year_min", "year_max", "price_min", "price_max")
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
LINK = "link:"  # "link:id": the page's own link that holds the entry's id
_URL_SAFE = "%/:=&?~#+!$,;'@()*[]"
_SLOT = re.compile(r"\{([^{}]+)\}")


class RecipeError(Exception):
    """The request can't be run with this recipe, or the page no longer fits it."""


class UnknownModel(RecipeError):
    """The site's own list has the make but not that model."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Name(_Strict):
    """A name people type -> the site's own values for it, and what the entries then have to say."""

    slots: dict[str, str]
    expect: dict[str, str]  # entry field -> text it must contain
    aliases: list[str] = Field(default_factory=list)
    children: dict[str, Name] = Field(default_factory=dict)


class Paging(_Strict):
    param: str
    size: int  # entries per page (a page may add a few promoted ones)
    start: int = 1  # the value of page 1
    step: int = 1
    landed: bool = False  # the site moves a search to an address of its own; later pages go on that one


class Source(_Strict):
    """Where the page keeps its data.

    json: the whole answer. script: <script id="name">. assigned: `name = {...}` or `name = JSON.parse("...")` in a
    script. jsonld: the list of the page's JSON-LD blocks. html: the page itself (paths are then CSS selectors).
    """

    kind: Literal["json", "script", "assigned", "jsonld", "html"]
    name: str = ""


class NamesFrom(_Strict):
    """Where the site lists its own names and ids. Paths as in the recipe (CSS for html sources)."""

    url: str
    source: Source
    items: str  # the list of makes
    label: str = "label"  # html: "" is the element's own text
    id: str = "id"  # html: "@value"
    # the models: a path inside a make; with {make} (the make's id) a path from the top of the same page; or, with
    # model_url, a path on that page
    models: str = ""
    # models listed inside another ("X5" in "Série X"): a path with {make} and {model} on the page of `models`.
    # Such a one fills {model} with its own id and {group} with the other's; {group} is empty for the rest.
    parts: str = ""
    model_url: str | None = None  # a page per make, with {make}, when models show only once a make is chosen
    model_source: Source | None = None  # default: as for makes
    model_label: str | None = None  # default: as for makes
    model_id: str | None = None


class SiteRecipe(_Strict):
    domain: str
    version: int
    route: Literal["http", "browser", "stealth"] = "http"
    url: str  # {slot} places are filled from `names`
    ranges: dict[str, str] = Field(default_factory=dict)  # year_min -> the site's parameter
    paging: Paging
    source: Source
    # Data sources: dotted paths, "*" steps into any key or index, "[key=year]" finds a
    # list's element by one of its values. html: CSS selectors.
    items: str  # the entries
    total: str | None = None  # the site's own result count; None: it shows none, so pages are read until they end
    total_source: Source | None = None  # when the count is kept elsewhere than the entries
    # field -> path, "a|b" (first with a value) or a template such as "/ad/{id}"
    # url also "link:id": the link on the page that holds the entry's id
    # html: "css@attribute", "css", "@attribute"
    fields: dict[str, str]
    year_slack: int = 0  # the site filters on model year but shows the registration date
    # What fills the {slots}: names the site lists with its own ids, or the words themselves joined by `slug`
    names: dict[str, Name] = Field(default_factory=dict)
    slug: str | None = None  # "-", "_" or "": first name -> {make}, the rest -> {model} ({Make}: capitalised)
    names_from: NamesFrom | None = None  # `names` was read from here; models per make are added on first use


def norm(text: Any) -> str:
    s = unicodedata.normalize("NFD", str(text)).lower()
    return " ".join(re.findall(r"[^\W_]+", "".join(c for c in s if not unicodedata.combining(c))))


_SPELLED = json.loads(SPELLINGS.read_text())
_GROUPS = [[norm(x) for x in g] for g in _SPELLED["groups"]]
_PATTERNS = [[(p, re.compile(p.replace("{}", "([a-z0-9]{1,3})"))) for p in ps] for ps in _SPELLED["patterns"]]


def spellings(text: str) -> list[str]:
    """A name and the other ways of writing it ("vw", "volkswagen")."""
    said = norm(text)
    if group := next((g for g in _GROUPS if said in g), None):
        return group
    for patterns in _PATTERNS:
        if m := next((m for _p, rx in patterns if (m := rx.fullmatch(said))), None):
            code = m.group(1)
            # a code of letters says it all by itself ("GLE"); one sign ("C", "3") doesn't
            alone = [code] if len(code) > 1 and code.isalpha() else []
            return list(dict.fromkeys([said, *(p.replace("{}", code) for p, _rx in patterns), *alone]))
    return [said]


def _member(name: Any, group: str) -> bool:
    """Is it one of the models people mean by a group ("320 GT", "3 series")? Sites often state only the model."""
    said = norm(group)
    for patterns in _PATTERNS:
        for _p, rx in patterns:
            if m := rx.fullmatch(said):
                code = m.group(1)
                forms = [f for kind, fs in _SPELLED["members"] if re.fullmatch(kind, code) for f in fs]
                return any(re.match(f.replace("{}", code) + r"(?![a-z0-9])", norm(name)) for f in forms)
    return False


def _file(folder: Path, domain: str) -> Path:
    name = domain.lower().removeprefix("www.").strip("/")
    if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", name):
        raise RecipeError(f"not a domain: {domain!r}")
    return folder / f"{name}.json"


def load(domain: str, home: Path | None = None) -> SiteRecipe | None:
    """The site's recipe: the newer of the one kept on this machine (<home>/recipes) and the one shipped with the
    code. The machine's own copy wins a tie: it also holds the names read so far."""
    found: list[SiteRecipe] = []
    for folder in ([home / "recipes"] if home else []) + [SITES]:
        try:
            path = _file(folder, domain)
        except RecipeError:
            return None
        if path.is_file():
            found.append(SiteRecipe.model_validate_json(path.read_text()))
    return max(found, key=lambda r: r.version, default=None)


def save(recipe: SiteRecipe, home: Path) -> Path:
    path = _file(home / "recipes", recipe.domain)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(recipe.model_dump(exclude_defaults=True), indent=2, ensure_ascii=False) + "\n")
    tmp.replace(path)
    return path


Slots = tuple[dict[str, str], dict[str, str]]  # what fills the address, what entries must say


def _take(words: str, names: dict[str, Name]) -> tuple[Name, str] | None:
    """The longest known name in the words, and the words left without it."""
    spelled = [(norm(s), n) for k, n in names.items() for own in (k, *n.aliases) for s in (own, *spellings(own))]
    for said, name in sorted(spelled, key=lambda x: -len(x[0])):
        if said and f" {said} " in f" {words} ":
            return name, f" {words} ".replace(f" {said} ", " ", 1).strip()
    return None


def _by_slug(recipe: SiteRecipe, words: list[str]) -> list[Slots]:
    """Every reading of the words as <make> <model>; the entries' own fields decide which one is right."""
    if len(words) < 2:
        raise RecipeError(f"the {recipe.domain} recipe needs a make and a model, not '{' '.join(words)}'")
    known = [k for k in range(1, len(words)) if any(" ".join(words[:k]) in g for g in _GROUPS)]
    cuts = known[-1:] or list(range(1, min(3, len(words))))
    out: list[Slots] = []
    for cut in cuts:
        make, model = " ".join(words[:cut]), " ".join(words[cut:])
        for said in dict.fromkeys((make, *spellings(make))):
            slots = {"make": said, "model": model, "Make": said.title(), "Model": model.title()}
            out.append(
                ({k: v.replace(" ", recipe.slug or "") for k, v in slots.items()}, {"make": make, "model": model})
            )
    return out


def asked(f: Filters) -> str:
    """The words as typed: `words` leaves out single letters ("Model S", "C-Class")."""
    typed = norm(f.text)
    return typed if f.words and {norm(w) for w in f.words} <= set(typed.split()) else norm(" ".join(f.words))


def resolve(recipe: SiteRecipe, f: Filters) -> list[Slots]:
    """The ways to fill the address for the words asked. Every word has to be used."""
    words, names = asked(f), recipe.names
    if not names:
        return _by_slug(recipe, words.split())
    slots: dict[str, str] = {}
    expect: dict[str, str] = {}
    while names:
        if slots and not words:
            raise RecipeError(f"the {recipe.domain} recipe needs a model too, not only '{asked(f)}'")
        got = _take(words, names)
        if got is None:
            has = ", ".join(list(names)[:12]) + (" ..." if len(names) > 12 else "")
            kind = UnknownModel if slots else RecipeError
            raise kind(f"'{words}' is not a name the {recipe.domain} recipe knows (has: {has})")
        name, words = got
        slots |= name.slots
        expect |= name.expect
        names = name.children
    if words:
        raise UnknownModel(f"the {recipe.domain} recipe can't search for '{words}'")
    return [(slots, expect)]


def covers(recipe: SiteRecipe, f: Filters) -> bool:
    """False when the words are only missing from a list written by hand, which says nothing about the site."""
    if not recipe.names or recipe.names_from:
        return True
    try:
        return bool(resolve(recipe, f))
    except RecipeError:
        return False


def build_url(recipe: SiteRecipe, slots: dict[str, str], f: Filters, page: int = 1) -> str:
    if missing := [s for s in _SLOT.findall(recipe.url) if s not in slots]:
        raise RecipeError(f"the {recipe.domain} recipe needs a {' and a '.join(missing)} to search")
    url = _SLOT.sub(lambda m: quote(slots[m.group(1)], safe=""), recipe.url)
    params: list[tuple[str, str]] = []
    for r in RANGES:
        value = getattr(f, r)
        if value is None:
            continue
        if r not in recipe.ranges:
            raise RecipeError(f"the {recipe.domain} recipe has no {r} filter")
        params.append((recipe.ranges[r], str(int(value))))
    if page > 1:
        params.append((recipe.paging.param, str(recipe.paging.start + (page - 1) * recipe.paging.step)))
    return url + (("&" if "?" in url else "?") + urlencode(params) if params else "")


def page_on(recipe: SiteRecipe, landed: str, page: int) -> str:
    """Page `page` of a search the site moved to an address of its own."""
    parts = urlsplit(landed)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != recipe.paging.param]
    q.append((recipe.paging.param, str(recipe.paging.start + (page - 1) * recipe.paging.step)))
    return parts._replace(query=urlencode(q), fragment="").geturl()


def unpack(data: Any, depth: int = 0) -> Any:
    """Data with the JSON texts inside it read too (a page's state often holds whole answers as text)."""
    if isinstance(data, str) and len(data) > 40 and data[0] in "{[" and data[-1] in "}]":
        try:
            return unpack(json.loads(data), depth + 1) if depth < 20 else data
        except ValueError:
            return data
    if isinstance(data, dict):
        return {k: unpack(v, depth + 1) for k, v in data.items()} if depth < 20 else data
    if isinstance(data, list):
        return [unpack(v, depth + 1) for v in data] if depth < 20 else data
    return data


def page_data(source: Source, body: bytes) -> Any:
    return unpack(_page_data(source, body))


def _page_data(source: Source, body: bytes) -> Any:
    text = body.decode("utf-8", "replace")
    try:
        if source.kind == "json":
            # a browser shows a JSON answer inside <pre>
            if text.lstrip().startswith("<"):
                text = "".join(lxml_html.fromstring(text).xpath("//pre//text()"))
            return json.loads(text)
        if source.kind == "script":
            m = re.search(rf'<script[^>]*\bid="{re.escape(source.name)}"[^>]*>(.*?)</script>', text, re.S)
            return json.loads(m.group(1)) if m else None
        if source.kind == "jsonld":
            return ld_blocks(text)
        m = re.search(rf"(?<![\w.$]){re.escape(source.name)}\s*=\s*(JSON\.parse\(\s*)?", text)
        if m is None:
            return None
        value = json.JSONDecoder().raw_decode(text, m.end())[0]
        return json.loads(value) if m.group(1) else value
    except (ValueError, TypeError):
        return None


_LD = re.compile(r"<script[^>]+application/ld\+json[^>]*>(.*?)</script>", re.I | re.S)


def ld_blocks(text: str) -> list[Any]:
    out = []
    for block in _LD.findall(text):
        try:
            out.append(json.loads(block))
        except ValueError:
            continue
    return out


def number(value: Any) -> int | None:
    """A count as data or as the site writes it ("1.359 coches", "2 599")."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        return int(value)
    m = re.search(r"\d{1,3}(?:[.,'\s\u00a0\u202f]\d{3})+(?!\d)|\d+", str(value))
    return int(re.sub(r"\D", "", m.group(0))) if m else None


def _css(el: Any, spec: str) -> str | None:
    """ "css@attribute", "css" (its text) or "@attribute" of the element itself; "a|b" takes the first with a value."""
    for one in spec.split("|"):
        css, _, attr = one.strip().rpartition("@") if "@" in one else (one.strip(), "", "")
        try:
            hits = CSSSelector(css)(el) if css.strip() else [el]
        except Exception as e:
            raise RecipeError(f"'{css}' is not a CSS selector lxml can use") from e
        for hit in hits:
            text = hit.get(attr) if attr else " ".join(hit.text_content().split())
            if text:
                return str(text)
    return None


def _read_html(recipe: SiteRecipe, body: bytes) -> tuple[list[dict[str, Any]], Any]:
    try:
        doc = lxml_html.fromstring(body.decode("utf-8", "replace"))
    except (ValueError, etree.ParserError) as e:
        raise RecipeError("the page is empty") from e
    for junk in doc.xpath("//script|//style"):
        junk.drop_tree()
    try:
        cards = CSSSelector(recipe.items)(doc)
    except Exception as e:
        raise RecipeError(f"'{recipe.items}' is not a CSS selector lxml can use") from e
    rows = [{k: v for k, spec in recipe.fields.items() if (v := _css(card, spec)) is not None} for card in cards]
    return rows, _css(doc, recipe.total) if recipe.total and not recipe.total_source else None


def fits(data: Any, path: str) -> int:
    """How many places a path with one or more [key=value] steps could mean; dig takes the first."""
    m = _STEP.match(path)
    head, rest = (m.group(0), path[m.end() + 1 :]) if m else (path, "")
    if not head:
        return int(data is not None)
    if isinstance(data, list) and head.startswith("["):
        wanted = [t.partition("=") for t in head[1:-1].split("&")]
        hits = [x for x in data if all(str(dig(x, k.replace("/", "."))) == v for k, _, v in wanted)]
        return sum(fits(x, rest) for x in hits)
    if head == "*":
        children = data.values() if isinstance(data, dict) else data if isinstance(data, list) else ()
        return next((n for c in children if (n := fits(c, rest))), 0)
    found = dig(data, head)
    return fits(found, rest) if found is not None else 0


_STEP = re.compile(r"\[[^\]]*\]|[^.]+")


def dig(data: Any, path: str) -> Any:
    """Follow a dotted path; "*" tries every child and returns the first that leads somewhere, "[key=year]" is the
    list's element whose `key` is "year" ("[a=1&b/0/c=2]": and b.0.c is "2")."""
    m = _STEP.match(path)
    head, rest = (m.group(0), path[m.end() + 1 :]) if m else (path, "")
    if head == "*":
        children = data.values() if isinstance(data, dict) else data if isinstance(data, list) else ()
        return next((v for c in children if (v := dig(c, rest) if rest else c) is not None), None)
    if isinstance(data, list) and head.startswith("["):
        wanted = [t.partition("=") for t in head[1:-1].split("&")]
        data = next((x for x in data if all(str(dig(x, k.replace("/", "."))) == v for k, _, v in wanted)), None)
    elif isinstance(data, list) and head.isdigit() and int(head) < len(data):
        data = data[int(head)]
    elif isinstance(data, dict):
        data = data.get(head)
    else:
        return None
    return dig(data, rest) if rest and data is not None else data


def _value(row: Any, spec: str) -> Any:
    if "{" in spec:
        spec = spec.removeprefix("text ")
        parts = {p: dig(row, p) for p in _SLOT.findall(spec)}
        if any(v in (None, "") for v in parts.values()):
            return None
        return _SLOT.sub(lambda m: str(parts[m.group(1)]), spec)
    return next((v for p in spec.split("|") if (v := dig(row, p)) not in (None, "")), None)


def _total(recipe: SiteRecipe, body: bytes) -> Any:
    source = recipe.total_source
    if source is None or not recipe.total:
        return None
    if source.kind != "html":
        return dig(page_data(source, body), recipe.total)
    try:
        return _css(lxml_html.fromstring(body.decode("utf-8", "replace")), recipe.total)
    except (ValueError, etree.ParserError):
        return None


def _hrefs(body: bytes) -> dict[str, str]:
    """Every id-like part of the page's links -> the first link that has it."""
    out: dict[str, str] = {}
    for href in re.findall(r"""<a\b[^>]*?\shref=["']([^"'#]+)""", body.decode("utf-8", "replace"), re.I):
        for part in re.findall(r"[A-Za-z0-9]*\d[A-Za-z0-9]*", href):
            out.setdefault(part, unescape(href))
    return out


def read_page(recipe: SiteRecipe, body: bytes) -> tuple[list[dict[str, Any]], int | None]:
    """(entries, the site's own total or None if the recipe has none).

    RecipeError when the page's data isn't where the recipe says."""
    if recipe.source.kind == "html":
        out, shown = _read_html(recipe, body)
    else:
        data = page_data(recipe.source, body)
        if data is None:
            raise RecipeError(f"the page has no data in {recipe.source.kind} '{recipe.source.name}'")
        rows, shown = dig(data, recipe.items), dig(data, recipe.total) if recipe.total else None
        if not isinstance(rows, list):
            raise RecipeError(f"the page no longer holds its entries at '{recipe.items}'")
        out = [{k: v for k, spec in recipe.fields.items() if (v := _value(row, spec)) is not None} for row in rows]
        if (spec := recipe.fields.get("url", "")).startswith(LINK):
            hrefs = _hrefs(body)
            for item, row in zip(out, rows, strict=True):
                if href := hrefs.get(str(_value(row, spec.removeprefix(LINK)))):
                    item["url"] = href
    total = number(_total(recipe, body) if recipe.total_source else shown)
    if total is None and recipe.total:
        raise RecipeError(f"the page no longer shows its total at '{recipe.total}'")
    for item in out:
        if "url" in item:
            item["url"] = quote(urljoin(f"https://www.{recipe.domain}/", str(item["url"]).strip()), safe=_URL_SAFE)
        if "year" in item:
            m = _YEAR.search(str(item["year"]))
            item["year"] = int(m.group(0)) if m else None
        if isinstance(item.get("price"), str):
            item["price"] = number(item["price"])
        for k in item.keys() - {"title", "url", "make", "model"}:
            if isinstance(item[k], str) and item[k].isdecimal():
                item[k] = int(item[k])
    return out, total


def others(recipe: SiteRecipe, expect: dict[str, str]) -> list[str]:
    """The site's other names, to spot an entry that names something else than was asked."""
    asked = {s for text in expect.values() for s in spellings(text)}
    names = [k for k in recipe.names if not asked & set(spellings(k))]
    names += [c for k, n in recipe.names.items() if k not in names for c in n.children]
    said = {s for n in names for s in spellings(n)} - asked
    return [s for s in said if len(s) > 2 and re.search("[a-z]{3}", s)]


def unnamed(item: dict[str, Any], expect: dict[str, str], other: list[str]) -> list[str]:
    """Asked fields an entry simply doesn't state (people leave the make out of a title), when it names nothing else.

    Only for a search made with the site's own names: the site then says what the entry is.
    """
    if not other or not item.get("title"):
        return []
    title = f" {norm(item['title'])} "
    if any(f" {o} " in title for o in other):
        return []
    return [k for k, text in expect.items() if not item.get(k) and not any(f" {s} " in title for s in spellings(text))]


def misfit(item: dict[str, Any], f: Filters, expect: dict[str, str], slack: int = 0) -> str | None:
    """Why an entry isn't what was asked, read from its own fields; None when it is."""
    if not item.get("title") or not item.get("url"):
        return "no title or link"
    for field, text in expect.items():
        own = item.get(field) or item["title"]  # a site without that field names it in the title
        named = any(f" {said} " in f" {norm(own)} " for said in spellings(text))
        if not named and not _member(item.get(field) or "", text):
            return f"{field} is {own!r}, not {text!r}"
    for lo, hi, field, give in ((f.year_min, f.year_max, "year", slack), (f.price_min, f.price_max, "price", 0)):
        if lo is None and hi is None:
            continue
        v = item.get(field)
        if not isinstance(v, int | float) or (lo is not None and v < lo - give) or (hi is not None and v > hi + give):
            return f"{field} is {v!r}"
    return None
