"""The recipe file (carstat/recipes/sites/<domain>.json) and the pure functions that use it.

A recipe holds the site's own search address, its own ids for names, its range parameters, its paging, where the
entries sit in the page's data and which field is which. Nothing here guesses: a name the recipe doesn't know, or
a range the site can't filter, raises RecipeError instead of running a wider search.
"""

from __future__ import annotations

import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlencode, urljoin

from pydantic import BaseModel, ConfigDict, Field

from carstat.discovery.query import Filters

SITES = Path(__file__).parent / "sites"
RANGES = ("year_min", "year_max", "price_min", "price_max")
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_SLOT = re.compile(r"\{([^{}]+)\}")


class RecipeError(Exception):
    """The request can't be run with this recipe, or the page no longer fits it."""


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


class Source(_Strict):
    """Where the page keeps its data: the whole body, a <script id=...>, or `window.<name> = JSON.parse("...")`."""

    kind: Literal["json", "script", "assigned"]
    name: str = ""


class SiteRecipe(_Strict):
    domain: str
    version: int
    route: Literal["http", "browser", "stealth"] = "http"
    url: str  # {slot} places are filled from `names`
    ranges: dict[str, str] = Field(default_factory=dict)  # year_min -> the site's parameter
    paging: Paging
    source: Source
    items: str  # path to the entries; "*" steps into any key or index
    total: str  # path to the site's own result count
    fields: dict[str, str]  # field -> path, "a|b" (first with a value) or "text {path}"
    year_slack: int = 0  # the site filters on model year but shows the registration date
    names: dict[str, Name]


def norm(text: Any) -> str:
    s = unicodedata.normalize("NFD", str(text)).lower()
    return " ".join(re.findall(r"[^\W_]+", "".join(c for c in s if not unicodedata.combining(c))))


@lru_cache
def load(domain: str) -> SiteRecipe | None:
    path = SITES / f"{domain.lower().removeprefix('www.').strip('/')}.json"
    if path.parent != SITES or not path.is_file():
        return None
    return SiteRecipe.model_validate_json(path.read_text())


def _take(words: str, names: dict[str, Name]) -> tuple[str, Name, str] | None:
    """The longest known name in the words, and the words left without it."""
    spelled = sorted(((norm(s), k) for k, n in names.items() for s in (k, *n.aliases)), key=lambda x: -len(x[0]))
    for said, key in spelled:
        if f" {said} " in f" {words} ":
            return key, names[key], f" {words} ".replace(f" {said} ", " ", 1).strip()
    return None


def resolve(recipe: SiteRecipe, f: Filters) -> tuple[dict[str, str], dict[str, str]]:
    """(slot values, what entries must say) for the words asked. Every word has to be known."""
    words, names = norm(" ".join(f.words)), recipe.names
    slots: dict[str, str] = {}
    expect: dict[str, str] = {}
    while names:
        got = _take(words, names)
        if got is None:
            raise RecipeError(f"'{words}' is not a name the {recipe.domain} recipe knows (has: {', '.join(names)})")
        _, name, words = got
        slots |= name.slots
        expect |= name.expect
        names = name.children
    if words:
        raise RecipeError(f"the {recipe.domain} recipe can't search for '{words}'")
    return slots, expect


def build_url(recipe: SiteRecipe, slots: dict[str, str], f: Filters, page: int = 1) -> str:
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


def page_data(source: Source, body: bytes) -> Any:
    text = body.decode("utf-8", "replace")
    try:
        if source.kind == "json":
            # a browser shows a JSON answer inside <pre>
            if text.lstrip().startswith("<"):
                from lxml import html as lxml_html

                text = "".join(lxml_html.fromstring(text).xpath("//pre//text()"))
            return json.loads(text)
        if source.kind == "script":
            m = re.search(rf'<script[^>]*\bid="{re.escape(source.name)}"[^>]*>(.*?)</script>', text, re.S)
            return json.loads(m.group(1)) if m else None
        m = re.search(rf"{re.escape(source.name)}\s*=\s*JSON\.parse\(", text)
        return json.loads(json.JSONDecoder().raw_decode(text, m.end())[0]) if m else None
    except (ValueError, TypeError):
        return None


def dig(data: Any, path: str) -> Any:
    """Follow a dotted path; "*" tries every child and returns the first that leads somewhere."""
    head, _, rest = path.partition(".")
    if head == "*":
        children = data.values() if isinstance(data, dict) else data if isinstance(data, list) else ()
        return next((v for c in children if (v := dig(c, rest) if rest else c) is not None), None)
    if isinstance(data, list) and head.isdigit() and int(head) < len(data):
        data = data[int(head)]
    elif isinstance(data, dict):
        data = data.get(head)
    else:
        return None
    return dig(data, rest) if rest and data is not None else data


def _value(row: Any, spec: str) -> Any:
    if "{" in spec:
        parts = {p: dig(row, p) for p in _SLOT.findall(spec)}
        if any(v in (None, "") for v in parts.values()):
            return None
        return _SLOT.sub(lambda m: str(parts[m.group(1)]), spec)
    return next((v for p in spec.split("|") if (v := dig(row, p)) not in (None, "")), None)


def read_page(recipe: SiteRecipe, body: bytes) -> tuple[list[dict[str, Any]], int]:
    """(entries, the site's own total). RecipeError when the page's data isn't where the recipe says."""
    data = page_data(recipe.source, body)
    rows, total = dig(data, recipe.items), dig(data, recipe.total)
    if not isinstance(rows, list) or not isinstance(total, int):
        raise RecipeError(f"the page no longer holds its entries at '{recipe.items}'")
    out = []
    for row in rows:
        item = {k: v for k, spec in recipe.fields.items() if (v := _value(row, spec)) is not None}
        if "url" in item:
            item["url"] = urljoin(f"https://www.{recipe.domain}/", str(item["url"]))
        if "year" in item:
            m = _YEAR.search(str(item["year"]))
            item["year"] = int(m.group(0)) if m else None
        out.append(item)
    return out, total


def misfit(item: dict[str, Any], f: Filters, expect: dict[str, str], slack: int = 0) -> str | None:
    """Why an entry isn't what was asked, read from its own fields; None when it is."""
    if not item.get("title") or not item.get("url"):
        return "no title or link"
    for field, text in expect.items():
        if norm(text) not in norm(item.get(field, "")):
            return f"{field} is {item.get(field)!r}"
    for lo, hi, field, give in ((f.year_min, f.year_max, "year", slack), (f.price_min, f.price_max, "price", 0)):
        if lo is None and hi is None:
            continue
        v = item.get(field)
        if not isinstance(v, int | float) or (lo is not None and v < lo - give) or (hi is not None and v > hi + give):
            return f"{field} is {v!r}"
    return None
