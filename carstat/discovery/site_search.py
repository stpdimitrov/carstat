"""site + query without a URL: find how the site searches, then fetch its results page.

Order of evidence, all read from the site's own home page (fetched through the normal router ladder, so a
protected site gets the same http -> browser -> stealth treatment):
  1. a template saved on the site profile (`PATCH /v1/sites/{domain} {"search_url": ".../search?q={query}"}`)
  2. schema.org SearchAction in JSON-LD (`"target": "https://site/search?q={search_term_string}"`)
  3. a GET <form> with a search box (type=search, role=search, or a usual name like q / query / s)
The template found is saved on the profile, so the home page is fetched once per site.
"""

from __future__ import annotations

import html
import json
import logging
import re
from typing import Any
from urllib.parse import quote_plus, urlencode, urljoin, urlsplit

from lxml import etree
from lxml import html as lxml_html

from carstat.core.models import Attempt, FetchRequest, FetchResult, JobStatus
from carstat.core.router import Router

log = logging.getLogger("carstat.site_search")

PLACEHOLDER = "{query}"
_SEARCH_NAMES = {
    "q", "query", "s", "search", "searchtext", "search_text", "search_query", "keyword", "keywords", "k", "kw",
    "term", "terms", "text", "w", "find", "searchterm", "search_term", "qs", "p",
}  # fmt: skip
_LD = re.compile(r"<script[^>]+application/ld\+json[^>]*>(.*?)</script>", re.I | re.S)
_FILLER = re.compile(r"^\s*(?:please\s+)?(?:search(?:\s+for)?|find|look\s+for|look\s+up)\s+", re.I)


def is_domain(site: str | None) -> bool:
    return bool(site and "." in site and " " not in site and "/" not in site.strip("/"))


def wants_site_search(req: FetchRequest) -> bool:
    return bool(req.query and not req.url and not req.op and is_domain(req.site))


def clean_query(q: str) -> str:
    """'search for blue lamp' -> 'blue lamp'."""
    return _FILLER.sub("", q).strip() or q.strip()


def apply(template: str, query: str) -> str:
    # unescape: JSON-LD in HTML often carries "&amp;" (also repairs templates saved before this fix)
    return html.unescape(template).replace(PLACEHOLDER, quote_plus(clean_query(query)))


def split_target(text: str) -> tuple[str | None, str | None, str | None]:
    """Free text from a person -> (url, site, query).

    'https://site.com/page'                  -> (url, None, None)
    'https://site.com/ search for blue lamp' -> (None, 'site.com', 'blue lamp')
    'site.com blue lamp'                      -> (None, 'site.com', 'blue lamp')
    'blue lamp'                              -> (None, None, 'blue lamp')
    """
    text = text.strip()
    head, _, rest = text.partition(" ")
    rest = rest.strip(" .,:;")
    looks_url = head.startswith(("http://", "https://"))
    if looks_url and not rest:
        return head, None, None
    if looks_url or (is_domain(head.rstrip("/")) and rest):
        host = (urlsplit(head if looks_url else f"https://{head}").hostname or "").removeprefix("www.")
        return None, host or None, clean_query(rest) if rest else None
    return None, None, text


def _ld_template(page: str) -> str | None:
    def walk(o: Any) -> str | None:
        if isinstance(o, list):
            for x in o:
                if t := walk(x):
                    return t
        elif isinstance(o, dict):
            acts = o.get("potentialAction")
            for a in acts if isinstance(acts, list) else [acts]:
                if isinstance(a, dict) and "SearchAction" in str(a.get("@type")):
                    target = a.get("target")
                    url = target.get("urlTemplate") if isinstance(target, dict) else target
                    qi = str(a.get("query-input", "search_term_string"))
                    name = re.search(r"name=(\w+)", qi)
                    var = name.group(1) if name else "search_term_string"
                    if isinstance(url, str) and f"{{{var}}}" in url:
                        return url.replace(f"{{{var}}}", PLACEHOLDER)
            for v in o.values():
                if isinstance(v, (dict, list)) and (t := walk(v)):
                    return t
        return None

    for block in _LD.findall(page):
        try:
            if t := walk(json.loads(block)):
                return t
        except ValueError:
            continue
    return None


def _form_template(page: str, base_url: str) -> str | None:
    try:
        doc = lxml_html.fromstring(page)
    except (ValueError, etree.ParserError):
        return None
    best: tuple[int, str] | None = None
    for form in doc.iter("form"):
        if (form.get("method") or "get").lower() != "get":
            continue
        inputs = list(form.iter("input"))
        box = None
        score = 0
        for inp in inputs:
            typ, name = (inp.get("type") or "text").lower(), (inp.get("name") or "")
            if not name or typ not in ("search", "text"):
                continue
            s = (3 if typ == "search" else 0) + (2 if name.lower() in _SEARCH_NAMES else 0)
            hint = " ".join(filter(None, [inp.get("placeholder"), inp.get("aria-label"), inp.get("id")])).lower()
            s += 1 if "search" in hint or "find" in hint else 0
            if s > score:
                box, score = inp, s
        if box is None:
            continue
        marks = " ".join(filter(None, [form.get("role"), form.get("id"), form.get("class"), form.get("action")]))
        score += 2 if "search" in marks.lower() else 0
        if score < 2:
            continue
        fixed = {
            i.get("name"): i.get("value") or ""
            for i in inputs
            if i is not box and i.get("name") and (i.get("type") or "").lower() == "hidden"
        }
        action = urljoin(base_url, form.get("action") or base_url).split("#")[0]
        params = urlencode(fixed)
        sep = "&" if "?" in action else "?"
        tpl = f"{action}{sep}{params + '&' if params else ''}{quote_plus(box.get('name') or 'q')}={PLACEHOLDER}"
        if best is None or score > best[0]:
            best = (score, tpl)
    return best[1] if best else None


def find_search_template(page: str | bytes, base_url: str) -> str | None:
    text = page.decode("utf-8", "replace") if isinstance(page, bytes) else page
    tpl = _ld_template(text) or _form_template(text, base_url)
    tpl = html.unescape(tpl) if tpl else None
    if tpl and urlsplit(tpl).hostname is None:
        tpl = urljoin(base_url, tpl)
    return tpl


def _merge(first: list[Attempt], *results: FetchResult) -> list[Attempt]:
    out = list(first)
    for r in results:
        out += r.attempts
    return out


async def fetch(router: Router, req: FetchRequest) -> tuple[FetchResult, str | None]:
    """Run a site+query request: catalog first (api-anything), then the site's own search page.

    Returns (result, search_url used or None). ESCALATE results bubble up unchanged, so the job
    continues on the browser pool and resolves again there.
    """
    if not wants_site_search(req):
        return await router.fetch(req), None
    # api-anything first; a miss here says nothing about the site's pages, so it isn't recorded
    first = await router.fetch(req.model_copy(update={"record_failure": False}))
    if first.status in (JobStatus.DONE, JobStatus.ESCALATE):
        return first, None
    assert req.site and req.query
    domain = req.site.removeprefix("www.").strip("/")
    profile = await router.profiles.get(domain)
    template = profile.search_url if profile else None
    home: FetchResult | None = None
    if not template:
        home_req = req.model_copy(update={"url": f"https://{domain}/", "query": None, "selectors": {}})
        home = await router.fetch(home_req)
        if home.status == JobStatus.ESCALATE:
            return home.model_copy(update={"attempts": _merge(first.attempts, home)}), None
        if home.status == JobStatus.DONE and home.raw:
            base = str(home.meta.get("final_url") or home_req.url)
            template = find_search_template(home.raw, base)
            if template:
                profile = await router.profiles.get(domain)
                if profile is not None:
                    profile.search_url = template
                    await router.profiles.put(profile)
                log.info("search template found", extra={"site": domain, "template": template})
        if not template:
            why = (
                f"no search form found on https://{domain}/"
                if home.status == JobStatus.DONE
                else f"home page of {domain} could not be fetched ({home.status.value})"
            )
            hint = f'set one: PATCH /v1/sites/{domain} {{"search_url": "https://{domain}/search?q={{query}}"}}'
            base_res = home if home.status != JobStatus.DONE else first
            return base_res.model_copy(
                update={
                    "status": JobStatus.NEEDS_HUMAN if home.status != JobStatus.NOT_FOUND else home.status,
                    "attempts": _merge(first.attempts, home),
                    "meta": {**base_res.meta, "site_search": f"{why}; {hint}"},
                }
            ), None
    url = apply(template, req.query)
    res = await router.fetch(req.model_copy(update={"url": url}))
    extra = [home] if home else []
    merged = _merge(first.attempts, *extra, res)
    return res.model_copy(update={"attempts": merged, "meta": {**res.meta, "site_search": url}}), url
