"""Generate candidate entry lists from every source, validate each the same way, keep the best.

Claude is asked only when no candidate passes, at most llm_calls_per_site times per process, and its answer
is held to the same validation. When the CSS recipe it wrote reproduces its own reading of the page, the
recipe is stored on the site profile and later pages of that layout never reach the model.
"""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import urljoin, urlsplit

from carstat.extract.items import MIN_ITEMS, decode_html, extract_item_groups
from carstat.extract.v2 import llm as llm_mod
from carstat.extract.v2 import recipe as recipe_mod
from carstat.extract.v2 import structured
from carstat.extract.v2.anchored import anchored_items
from carstat.extract.v2.compact import compact
from carstat.extract.v2.validate import Verdict, best, has_entry_id, judge

log = logging.getLogger(__name__)
MAX_RECIPES = 4
_RECIPE_AGREE = 0.6  # share of Claude's entry links the recipe must also find to be kept


def _site(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


def _candidates(page: str, base_url: str, profile: Any, json_calls: list[Any] | None) -> list[Verdict]:
    out: list[Verdict] = []
    for n, r in enumerate(getattr(profile, "extract_recipes", None) or []):
        try:
            out.append(judge(f"recipe#{n}", recipe_mod.apply(r, page, base_url), base_url))
        except Exception as e:  # a stored recipe that no longer parses: ignore it
            log.debug("recipe %s failed: %s", n, e)
    for label, items in structured.candidates(page, base_url):
        out.append(judge(label, items, base_url))
    for call in json_calls or []:
        if not isinstance(call, dict) or call.get("data") is None or not 200 <= int(call.get("status") or 0) < 300:
            continue
        for label, items in structured.json_candidates(call["data"], base_url, f"data call {call.get('url')}"):
            v = judge(label, items, base_url)
            v.call = {k: call.get(k) for k in ("url", "method", "post")}
            out.append(v)
    for n, group in enumerate(extract_item_groups(page, base_url, limit=6)):
        out.append(judge(f"html#{n}", group, base_url))
    if anchored := anchored_items(page, base_url):
        out.append(judge("links", anchored, base_url))
    if page_links_records(page, base_url) or any(v.ids >= 0.8 and v.clean >= MIN_ITEMS for v in out):
        for v in out:
            v.ids_required = True
    return out


_HREF = re.compile(r"""href\s*=\s*["']([^"'#\s]+)""", re.I)


def page_links_records(page: str, base_url: str, at_least: int = 6) -> bool:
    """The page links several records by id (/details/...-26444248/): its listing is among those links,
    so a list of id-less links (filters, facets, categories) is not the listing."""
    host = urlsplit(base_url).hostname
    seen: set[str] = set()
    for m in _HREF.finditer(page):
        url = urljoin(base_url, m.group(1))
        if url in seen or not structured._same_site(urlsplit(url).hostname, host):
            continue
        if has_entry_id(url):
            seen.add(url)
            if len(seen) >= at_least:
                return True
    return False


def _looks_listy(verdicts: list[Verdict], page: str, base_url: str) -> bool:
    """Worth a model call: some source saw a repeated group of entries, even if none passed."""
    return any(v.total >= MIN_ITEMS for v in verdicts)


def _from_llm_entries(entries: list[Any], base_url: str) -> list[dict[str, Any]]:
    out = []
    for e in entries:
        if getattr(e, "kind", "entry") not in ("entry", "listing", None, ""):
            continue  # ads (sponsored, lease, finance) and other kinds of item: not entries of this list
        item: dict[str, Any] = {
            k: v for k, v in e.model_dump(exclude={"kind", "fields"}).items() if v not in (None, "")
        }
        for p in e.fields:
            key = re.sub(r"[^\w]+", "_", p.name.lower()).strip("_")[:40]
            if key and key not in item and p.value:
                item[key] = p.value
        if item.get("url"):
            item["url"] = urljoin(base_url, str(item["url"]).strip())
        item["text"] = " | ".join(f"{k}: {v}" for k, v in item.items() if k != "url")
        out.append(item)
    return out


async def _ask_llm(
    page: str, base_url: str, profile: Any, verdicts: list[Verdict]
) -> tuple[Verdict | None, dict[str, Any]]:
    site = _site(base_url)
    info: dict[str, Any] = {}
    if urlsplit(base_url).path.strip("/") == "" and not urlsplit(base_url).query:
        info["llm"] = "not asked: a front page is for navigation, not a listing"
        return None, info
    client = llm_mod.get_llm(profile)
    if client is None or not llm_mod.budget_left(site):
        info["llm"] = f"off ({llm_mod.off_reason(profile) or 'turned off'})" if client is None else "budget spent"
        return None, info
    from carstat.config import get_settings

    text = compact(page, get_settings().llm_max_page_chars)
    if len(text) < 200:
        return None, info
    try:
        read, i, o = await client.read_listing(text, base_url)
    except Exception as e:
        info["llm"] = llm_mod.failed(e)
        return None, info
    llm_mod.record(site, i, o, client)
    info["llm"] = {"input_tokens": i, "output_tokens": o}
    if not read.is_listing or not read.entries:
        info["llm_said"] = "not a listing"
        return None, info
    direct = judge("llm", _from_llm_entries(read.entries, base_url), base_url)
    chosen: Verdict | None = direct if direct.ok else None
    if read.recipe is not None:
        raw = read.recipe.model_dump()
        raw["fields"] = [{"name": f.name, "css": f.css} for f in read.recipe.fields]
        r = recipe_mod.Recipe.model_validate(raw)
        via = judge("recipe(new)", recipe_mod.apply(r, page, base_url), base_url)
        want = {i["url"] for i in direct.items}
        got = {i["url"] for i in via.items}
        agree = len(want & got) / len(want) if want else 0.0
        info["recipe"] = {"agree": round(agree, 2), "clean": via.clean, "total": via.total}
        if via.ok and agree >= _RECIPE_AGREE:
            if profile is not None:
                kept = [x for x in profile.extract_recipes if x != r.model_dump()]
                profile.extract_recipes = [r.model_dump(), *kept][:MAX_RECIPES]
                info["recipe"]["saved"] = True
            if chosen is None or via.clean >= chosen.clean:
                chosen = via  # the recipe reads the whole page, including entries past the model's 60
    return chosen, info


def _result(win: Verdict | None, verdicts: list[Verdict], info: dict[str, Any]) -> dict[str, Any]:
    ok = sorted((v for v in verdicts if v.ok and v is not win), key=lambda v: -v.score)
    return {
        "items": win.items if win else [],
        "lists": [v.items for v in ok[:4]],
        "extract": {
            "engine": "v2",
            "source": win.source if win else None,
            "dropped": (win.total - win.clean) if win else 0,
            "candidates": [v.describe() for v in sorted(verdicts, key=lambda v: -v.score)[:6]],
            **info,
        },
        **({"data_call": win.call} if win is not None and win.call else {}),
    }


def extract_sync(page_html: str | bytes, base_url: str, profile: Any = None) -> dict[str, Any]:
    """Without the model: recipes, structured data and layout groups only."""
    page = decode_html(page_html)
    verdicts = _candidates(page, base_url, profile, None)
    return _result(best(verdicts), verdicts, {})


async def extract(
    page_html: str | bytes, base_url: str, profile: Any = None, json_calls: list[Any] | None = None
) -> dict[str, Any]:
    page = decode_html(page_html)
    verdicts = _candidates(page, base_url, profile, json_calls)
    win = best(verdicts)
    info: dict[str, Any] = {}
    # a clean structured or recipe list needs no model; a layout-only guess with dropped entries does
    trusted = (
        win is not None
        and (not win.source.startswith("html") or win.ratio >= 0.95)
        and (win.ids >= 0.8 or not win.ids_required)
    )
    if not trusted and _looks_listy(verdicts, page, base_url):
        got, info = await _ask_llm(page, base_url, profile, verdicts)
        if got is not None:
            verdicts.append(got)
            if win is None or got.clean >= win.clean * 0.8:
                win = got
    return _result(win, verdicts, info)
