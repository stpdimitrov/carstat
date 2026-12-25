"""The site's own names and ids ("Skoda" is 93), read from the lists the site itself shows."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

from lxml import etree
from lxml import html as lxml_html
from lxml.cssselect import CSSSelector

from carstat.core.models import FetchRequest, JobStatus, Route
from carstat.core.router import Router
from carstat.discovery.query import Filters
from carstat.recipes.model import (
    Name,
    RecipeError,
    SiteRecipe,
    Source,
    _css,
    _take,
    asked,
    dig,
    fits,
    norm,
    page_data,
    save,
)

_COUNT = re.compile(r"\s*[(\[]\s*[\d.,\s]+[)\]]\s*$")  # "Octavia (1 981)"


def _rows(source: Source, body: bytes, path: str) -> list[Any]:
    if source.kind == "html":
        try:
            return list(CSSSelector(path)(lxml_html.fromstring(body.decode("utf-8", "replace"))))
        except (ValueError, etree.ParserError) as e:
            raise RecipeError("the page with the names is empty") from e
        except Exception as e:
            raise RecipeError(f"'{path}' is not a CSS selector lxml can use") from e
    rows = dig(page_data(source, body), path)
    if isinstance(rows, dict):  # {"93": {"name": ..}} or {"skoda": "Skoda"}
        rows = [{"key": k, **v} if isinstance(v, dict) else {"key": k, "value": v} for k, v in rows.items()]
    return rows if isinstance(rows, list) else []


def _pair(row: Any, label: str, ident: str, html: bool) -> tuple[str, str] | None:
    """(name, id). A page writes a count behind the name; in data, brackets are part of it ("911 (992)")."""
    said, value = (_css(row, label), _css(row, ident)) if html else (dig(row, label), dig(row, ident))
    text = str(said or "").strip()
    text = _COUNT.sub("", text) if html else text
    if not norm(text) or value in (None, "") or isinstance(value, dict | list):
        return None
    return text, str(value)


def _plain(names: list[str]) -> dict[str, str]:
    """name -> the name without a remark in brackets ("911 (All)" -> "911"), when no other has that one."""
    bare = {n: re.sub(r"\s*\([^()]*\)\s*$", "", n) or n for n in names}
    seen = [norm(b) for b in bare.values()]
    return {n: b if seen.count(norm(b)) == 1 else n for n, b in bare.items()}


def _models(recipe: SiteRecipe, rows: list[Any], data: Any = None, make: str = "") -> dict[str, Name]:
    at = recipe.names_from
    assert at is not None
    label, ident = at.model_label or at.label, at.model_id or at.id
    html = (at.model_source or at.source).kind == "html"

    def listed(rows: list[Any], more: dict[str, str]) -> dict[str, Name]:
        found: dict[str, str] = {}
        for row in rows:
            if got := _pair(row, label, ident, html):
                found.setdefault(*got)
        plain = _plain(list(found))
        return {plain[n]: Name(slots={"model": v, **more}, expect={"model": plain[n]}) for n, v in found.items()}

    if not at.parts:
        return listed(rows, {})
    models = listed(rows, {"group": ""})
    parts: list[tuple[str, Name]] = []
    for name in list(models.values()):
        group = name.slots["model"]
        inside = dig(data, at.parts.replace("{make}", make).replace("{model}", group))
        if isinstance(inside, list) and (kids := listed(inside, {"group": group})):
            parts += kids.items()
            # its entries name the part, so only the field with the group's own name can say they fit
            name.expect = {"group": name.expect["model"]}
    # a part listed in two groups would find only some of its entries: that name stays unknown
    said = [norm(n) for n, _ in parts] + [norm(n) for n in models]
    return models | {n: part for n, part in parts if said.count(norm(n)) == 1}


async def _open(router: Router, recipe: SiteRecipe, req: FetchRequest, url: str) -> bytes:
    route = Route[recipe.route.upper()]
    res = await router.fetch(req.model_copy(update={"url": url, "query": None, "start_route": route, "selectors": {}}))
    if res.status != JobStatus.DONE or not res.raw:
        raise RecipeError(f"the page with the names, {url}, could not be fetched")
    return res.raw


async def complete(
    router: Router, recipe: SiteRecipe, req: FetchRequest, f: Filters, home: Path | None = None
) -> SiteRecipe:
    """The recipe with the names this search needs: every make once, a make's models the first time it is asked."""
    at = recipe.names_from
    if at is None:
        return recipe
    names = dict(recipe.names)
    if not names:
        body = await _open(router, recipe, req, at.url)
        data = page_data(at.source, body) if at.source.kind != "html" else None
        for row in _rows(at.source, body, at.items):
            if got := _pair(row, at.label, at.id, at.source.kind == "html"):
                inside = None
                if at.models and not at.model_url and isinstance(row, dict):
                    own = "{make}" not in at.models
                    path = at.models.replace("{make}", got[1])
                    if not own and (n := fits(data, path)) > 1:
                        raise RecipeError(
                            f"names_from.models fits {n} different lists for '{got[0]}': add what tells the list of "
                            f"models from the others, as in [kind=..&key={got[1]}]"
                        )
                    inside = dig(row if own else data, path)
                kids = _models(recipe, inside, data, got[1]) if isinstance(inside, list) else {}
                names.setdefault(got[0], Name(slots={"make": got[1]}, expect={"make": got[0]}, children=kids))
        if not names:
            raise RecipeError(f"no names at '{at.items}' on {at.url}")
    hit = _take(asked(f), names)
    if at.model_url and hit and hit[1] and not hit[0].children:
        make = hit[0]
        url = at.model_url.replace("{make}", quote(make.slots["make"], safe=""))
        page = await _open(router, recipe, req, url)
        source, ident = at.model_source or at.source, make.slots["make"]
        data = page_data(source, page) if at.parts and source.kind != "html" else None
        kids = _models(recipe, _rows(source, page, at.models.replace("{make}", ident)), data, ident)
        if not kids:
            raise RecipeError(f"the {len(names)} makes are right, keep them; but no models at '{at.models}' on {url}")
        names = {k: n.model_copy(update={"children": kids}) if n is make else n for k, n in names.items()}
    if names == recipe.names:
        return recipe
    recipe = recipe.model_copy(update={"names": names})
    if home is not None:
        save(recipe, home)
    return recipe
