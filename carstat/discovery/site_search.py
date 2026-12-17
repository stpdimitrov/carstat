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

from carstat.core.models import Attempt, FetchRequest, FetchResult, JobStatus, Route
from carstat.core.router import Router
from carstat.discovery.pagination import json_total, paginate

log = logging.getLogger("carstat.site_search")

PLACEHOLDER = "{query}"
_SEARCH_NAMES = {
    "q", "query", "s", "search", "searchtext", "search_text", "search_query", "keyword", "keywords", "k", "kw",
    "term", "terms", "text", "w", "find", "searchterm", "search_term", "qs", "p",
}  # fmt: skip
_GUARD = re.compile(r"token|captcha|recaptcha|turnstile|hcaptcha", re.I)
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
        if any(
            (i.get("type") or "").lower() == "hidden" and not i.get("value") and _GUARD.search(i.get("name") or "")
            for i in inputs
        ):
            continue  # an empty token the page's script fills in (reCAPTCHA etc.): only a person can submit it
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


def _is_root(url: str | None) -> bool:
    if not url:
        return False
    u = urlsplit(url)
    return u.path in ("", "/") and not u.query


def _title(raw: bytes | None) -> str | None:
    if not raw:
        return None
    m = re.search(rb"<title[^>]*>(.*?)</title>", raw[:200_000], re.I | re.S)
    return html.unescape(m.group(1).decode("utf-8", "replace")).strip() if m else None


def landed_on_home(res: FetchResult, requested: str, home: FetchResult | None) -> bool:
    """Asked for a search/category page, got the site's front page back (redirect or same content)."""
    if res.status != JobStatus.DONE or _is_root(requested):
        return False
    if _is_root(str(res.meta.get("final_url") or "")):
        return True
    if home is not None and home.raw and res.raw:
        if home.raw == res.raw:
            return True
        canon = res.data.get("canonical") if isinstance(res.data, dict) else None
        if _is_root(canon) and _title(home.raw) == _title(res.raw):
            return True
    return False


_TOKEN = re.compile(r"[a-z0-9]+")


def _tokens(q: str) -> list[str]:
    return [t for t in _TOKEN.findall(clean_query(q).lower()) if len(t) >= 2]


def find_query_links(page: str | bytes, base_url: str, query: str) -> list[tuple[str, set[str]]]:
    """Links on the page whose path segments or text name the query's words, best first.

    The universal fallback when a site has no usable search box: most sites have category / brand /
    topic pages (/acme/, /lamps/desk/, /tag/sqlite) that list exactly what a search would.
    """
    text = page.decode("utf-8", "replace") if isinstance(page, bytes) else page
    try:
        doc = lxml_html.fromstring(text)
    except (ValueError, etree.ParserError):
        return []
    want = _tokens(query)
    host = urlsplit(base_url).hostname
    scored: dict[str, tuple[int, int, set[str]]] = {}
    for a in doc.iter("a"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        url = urljoin(base_url, href).split("#")[0]
        u = urlsplit(url)
        if u.hostname != host or _is_root(url):
            continue
        words = set(_TOKEN.findall(u.path.lower())) | set(_TOKEN.findall((a.text_content() or "").lower()))
        hit = {t for t in want if t in words}
        if not hit:
            continue
        depth = len([p for p in u.path.split("/") if p])
        prev = scored.get(url)
        if prev is None or len(hit) > prev[0]:
            scored[url] = (len(hit), depth, hit)
    ranked = sorted(scored.items(), key=lambda kv: (-kv[1][0], kv[1][1], len(kv[0])))
    return [(url, hit) for url, (_n, _d, hit) in ranked]


def _keep_matching(res: FetchResult, words: set[str]) -> tuple[FetchResult, str]:
    """Narrow a listing to items naming every remaining query word (if any item does)."""
    data = res.data if isinstance(res.data, dict) else None
    items = data.get("items") if data else None
    if not words or not items:
        return res, ""
    keep = [i for i in items if all(w in str(i).lower() for w in words)]
    if not keep:
        return res, f"; no item mentions {' '.join(sorted(words))}, kept all {len(items)}"
    assert data is not None
    return res.model_copy(
        update={"data": {**data, "items": keep}}
    ), f"; kept {len(keep)}/{len(items)} items matching {' '.join(sorted(words))}"


def _json_total(res: FetchResult) -> FetchResult:
    """An API answer (api-anything) that reports its own total: surface it in the job's stats."""
    if res.status != JobStatus.DONE or res.route not in (Route.CATALOG, Route.LEARN):
        return res
    found = json_total(res.data)
    if not found:
        return res
    note = ", ".join(f"{k}={v}" for k, v in found.items())
    return res.model_copy(update={"meta": {**res.meta, "pagination": f"API reports {note}", **found}})


async def _pages(router: Router, req: FetchRequest, res: FetchResult, url: str) -> FetchResult:
    """Follow the listing's next pages (req.max_pages) and add a note on how far it went."""
    from carstat.config import get_settings

    return await paginate(router, req, res, url, max_pages=req.max_pages, cap=get_settings().max_pages_cap)


async def _home(router: Router, req: FetchRequest, domain: str) -> FetchResult:
    return await router.fetch(req.model_copy(update={"url": f"https://{domain}/", "query": None, "selectors": {}}))


async def fetch(router: Router, req: FetchRequest) -> tuple[FetchResult, str | None]:
    """Run a site+query request.

    1. api-anything (catalog/learn), once.
    2. the site's search page (saved/found template), unless the site is known to bounce it.
    3. the site's own links that name the query (category/brand/topic pages), up to two hops,
       narrowed to the items that mention the remaining words.
    A search that comes back as the front page is never reported as done.
    Returns (result, page used or None). ESCALATE bubbles up so the browser pool resolves again.
    """
    if not wants_site_search(req):
        res = await router.fetch(req)
        if req.url and res.raw is not None and res.route is not None and res.route >= Route.HTTP:
            res = await _pages(router, req, res, req.url)
        return _json_total(res), None
    # api-anything first; a miss here says nothing about the site's pages, so it isn't recorded
    first = await router.fetch(req.model_copy(update={"record_failure": False}))
    if first.status in (JobStatus.DONE, JobStatus.ESCALATE):
        return _json_total(first), None
    assert req.site and req.query
    domain = req.site.removeprefix("www.").strip("/")
    page_req = req.model_copy(update={"query": None})  # the catalog already had its turn
    attempts = list(first.attempts)
    notes: list[str] = []
    profile = await router.profiles.get(domain)
    template = profile.search_url if profile and not profile.search_url_unusable else None
    home: FetchResult | None = None

    def done(res: FetchResult, url: str | None, note: str) -> tuple[FetchResult, str | None]:
        merged = attempts + list(res.attempts)
        return res.model_copy(update={"attempts": merged, "meta": {**res.meta, "site_search": note}}), url

    async def get_home() -> FetchResult:
        nonlocal home
        if home is None:
            home = await _home(router, req, domain)
            attempts.extend(home.attempts)
        return home

    # -- 2. search page
    if not template and not (profile and profile.search_url_unusable):
        h = await get_home()
        if h.status == JobStatus.ESCALATE:
            return h.model_copy(update={"attempts": list(attempts)}), None
        if h.status == JobStatus.DONE and h.raw:
            template = find_search_template(h.raw, str(h.meta.get("final_url") or f"https://{domain}/"))
            if template:
                await _save(router, domain, search_url=template)
    if template:
        url = apply(template, req.query)
        res = await router.fetch(page_req.model_copy(update={"url": url}))
        if res.status == JobStatus.ESCALATE:
            return res.model_copy(update={"attempts": attempts + list(res.attempts)}), None
        if res.status == JobStatus.DONE and not landed_on_home(res, url, home):
            return done(await _pages(router, page_req, res, url), url, url)
        attempts.extend(res.attempts)
        if res.status == JobStatus.DONE:  # bounced to the front page (e.g. a search box behind a bot check)
            notes.append(f"search page {url} returned the home page")
            await _save(router, domain, search_url_unusable=True)

    # -- 3. the site's own links that name the query
    h = await get_home()
    if h.status == JobStatus.ESCALATE:
        return h.model_copy(update={"attempts": list(attempts)}), None
    if h.status == JobStatus.DONE and h.raw:
        page, base = h, str(h.meta.get("final_url") or f"https://{domain}/")
        remaining = set(_tokens(req.query))
        used: str | None = None
        for _hop in range(2):
            links = [(u, hit) for u, hit in find_query_links(page.raw or b"", base, " ".join(remaining)) if u != used]
            if not links:
                break
            url, hit = links[0]
            res = await router.fetch(page_req.model_copy(update={"url": url}))
            if res.status == JobStatus.ESCALATE:
                return res.model_copy(update={"attempts": attempts + list(res.attempts)}), None
            if res.status != JobStatus.DONE or landed_on_home(res, url, home):
                attempts.extend(res.attempts)
                break
            if used is not None:  # an earlier hop's page is replaced by a narrower one
                attempts.extend(page.attempts)
            page, base, used, remaining = res, str(res.meta.get("final_url") or url), url, remaining - hit
            if not remaining:
                break
        if used is not None:
            narrowed, how = _keep_matching(await _pages(router, page_req, page, used), remaining)
            return done(narrowed, used, f"{'; '.join(notes) + '; ' if notes else ''}browsed {used}{how}")
        notes.append(f"no link on https://{domain}/ names {' '.join(_tokens(req.query))}")
    elif h.status != JobStatus.DONE:
        notes.append(f"home page of {domain} could not be fetched ({h.status.value})")

    hint = f'set a search or listing page: PATCH /v1/sites/{domain} {{"search_url": "https://{domain}/...{{query}}"}}'
    base_res = home or first
    status = JobStatus.NOT_FOUND if base_res.status == JobStatus.NOT_FOUND else JobStatus.NEEDS_HUMAN
    return base_res.model_copy(
        update={
            "status": status,
            "data": None,  # never store the front page as the answer to a search
            "attempts": attempts,
            "meta": {**base_res.meta, "site_search": "; ".join([*notes, hint])},
        }
    ), None


async def _save(router: Router, domain: str, **changes: Any) -> None:
    profile = await router.profiles.get(domain)
    if profile is None:
        from carstat.core.router.profiles import SiteProfile

        profile = SiteProfile(domain=domain)
    for k, v in changes.items():
        setattr(profile, k, v)
    await router.profiles.put(profile)
    log.info("site search profile updated", extra={"site": domain, **changes})
