"""site + query without a URL: find how the site searches, then fetch its results page.

Order of evidence, all read from the site's own home page (fetched through the normal router ladder, so a
protected site gets the same http -> browser -> stealth treatment):
  1. a template saved on the site profile (`PATCH /v1/sites/{domain} {"search_url": ".../search?q={query}"}`)
  2. schema.org SearchAction in JSON-LD (`"target": "https://site/search?q={search_term_string}"`)
  3. a GET <form> with a search box (type=search, role=search, or a usual name like q / query / s)
The template found is saved on the profile, so the home page is fetched once per site.
"""

from __future__ import annotations

import asyncio
import html
import itertools
import json
import logging
import re
import time
from typing import Any
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urlencode, urljoin, urlsplit, urlunsplit

from lxml import etree
from lxml import html as lxml_html

from carstat.config import get_settings
from carstat.core.models import Attempt, FetchRequest, FetchResult, JobStatus, Outcome, Route
from carstat.core.router import Router
from carstat.discovery.forms import best_fill, read_forms, search_page_links
from carstat.discovery.pagination import json_total, paginate
from carstat.discovery.query import Filters, item_matches, merge, parse
from carstat.discovery.utility import is_utility, names_all, searched_for
from carstat.extract.api_rows import api_rows, describe
from carstat.extract.items import decode_html, extract_item_groups, extract_items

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


SEARCH_BUDGET_S = 300  # seconds one site search may spend fetching pages before it gives up


def wants_site_search(req: FetchRequest) -> bool:
    return bool(req.query and not req.url and not req.op and is_domain(req.site))


def clean_query(q: str) -> str:
    """'search for blue lamp' -> 'blue lamp'."""
    return _FILLER.sub("", q).strip() or q.strip()


def apply(template: str, query: str) -> str:
    """Fill a search URL template: {query} (form-encoded, as typed), {query_path} (word/word) and
    {query_slug} (word-word), both transliterated to Latin letters."""
    # path slugs are written in Latin letters on most sites: /mezonet for "мезонет"
    words = [quote_plus(translit(w)) for w in clean_query(query).lower().split()]
    # unescape: JSON-LD in HTML often carries "&amp;" (also repairs templates saved before this fix)
    return (
        html.unescape(template)
        .replace(PLACEHOLDER, quote_plus(clean_query(query)))
        .replace("{query_path}", "/".join(words))
        .replace("{query_slug}", "-".join(words))
    )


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


_TOKEN = re.compile(r"[^\W_]+", re.U)  # any script: "мезонет", "straße", "550"
_LABEL_MAX_WORDS = 6
_DETAIL_ID = re.compile(r"\d{6,}")  # a long id in the path: one entry, not a listing
_COUNTED = re.compile(r"\(\s*\d[\d\s.,]*\)\s*$")  # "Lamps (1 250)": a category with its count
# Cyrillic -> Latin the way sites write it in their paths (/mezonet, /dvustaen, /zhilishta)
_CYR = "абвгдеёжзийклмнопрстуфхцчшщъыьэюяєіїґ"
_LAT_WORDS = "a b v g d e e zh z i y k l m n o p r s t u f h ts ch sh sht a y y e yu ya ye i yi g"
_LAT = _LAT_WORDS.split()
_TRANSLIT = str.maketrans(dict(zip(_CYR, _LAT, strict=True)))


def translit(word: str) -> str:
    return word.lower().translate(_TRANSLIT)


def _tokens(q: str) -> list[str]:
    return [t for t in _TOKEN.findall(clean_query(q).lower()) if len(t) >= 2]


def _named(token: str, words: set[str]) -> bool:
    """A query word is named by a link when its path or text has it as typed or transliterated."""
    return token in words or translit(token) in words


def find_query_links(page: str | bytes, base_url: str, query: str) -> list[tuple[str, set[str]]]:
    """Links on the page whose path segments or text name the query's words, best first.

    The universal fallback when a site has no usable search box: most sites have category / brand /
    topic pages (/acme/, /lamps/desk/, /tag/sqlite) that list exactly what a search would.
    """
    text = decode_html(page)
    try:
        doc = lxml_html.fromstring(text)
    except (ValueError, etree.ParserError):
        return []
    want = _tokens(query)
    host = urlsplit(base_url).hostname
    # the page's own listed items are usually single entries (detail pages), not lists of what was asked
    # for: they rank after other links. A listed link that shows a count ("Мезонети в София (38637)") is a
    # category, and an ad with a long id in its path is dropped below.
    entries = {
        i.get("url")
        for i in extract_items(text, base_url)
        if isinstance(i, dict) and not _COUNTED.search(str(i.get("title") or i.get("text") or ""))
    }
    scored: dict[str, tuple[int, bool, int, set[str]]] = {}
    for a in doc.iter("a"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        url = urljoin(base_url, href).split("#")[0]
        u = urlsplit(url)
        if u.hostname != host or _is_root(url) or _DETAIL_ID.search(u.path):
            continue
        if is_utility([p for p in u.path.split("/") if p]):  # "sell your acme", a dealer's own page
            continue
        text_q = searched_for(url)
        if text_q is not None and not names_all(text_q, sorted(want)):
            continue  # a search for other words ("acme 4x4" for "fiat acme") is another search
        path = unquote(u.path).lower()
        label = _TOKEN.findall((a.text_content() or "").lower())
        # a link's text names a category only when it is a label ("Acme", "Lamps"): a card's text
        # ("Acme X4 desk lamp ... from £540 a month") names numbers that have nothing to do with the link
        words = set(_TOKEN.findall(path)) | (set(label) if len(label) <= _LABEL_MAX_WORDS else set())
        hit = {t for t in want if _named(t, words)}
        if not hit:
            continue
        depth = len([p for p in u.path.split("/") if p])
        prev = scored.get(url)
        if prev is None or len(hit) > prev[0]:
            scored[url] = (len(hit), url in entries, depth, hit)
    # ties: non-entries, shallower, then page order (a site lists its main section, e.g. sales, first)
    ranked = sorted(scored.items(), key=lambda kv: (-kv[1][0], kv[1][1], kv[1][2]))
    return [(url, v[3]) for url, v in ranked]


def _items_of(res: FetchResult) -> list[Any] | None:
    data = res.data if isinstance(res.data, dict) else None
    items = data.get("items") if data else None
    return items if isinstance(items, list) else None


def by_content(res: FetchResult, words: list[str]) -> FetchResult:
    """Keep the page's list that names the words most: the biggest repeated group can be the wrong one
    (filter options, teasers), and of the page's own data calls only the search answers the words."""
    meta = dict(res.meta)
    lists = meta.pop("data_lists", None)
    res = res.model_copy(update={"meta": meta})
    items = _items_of(res)
    if res.status != JobStatus.DONE or items is None or not words:
        return res
    want = Filters(words=words)

    v2 = isinstance(res.data, dict) and isinstance(res.data.get("extract"), dict)

    def hits(entries: list[Any]) -> float:
        n = sum(item_matches(i, want) for i in entries if isinstance(i, dict))
        if not v2:
            return n
        # v2 lists all passed validation: word hits weigh by how many entries link a record by id, so a
        # strip of category links that repeat the search words (#q:volkswagen+golf) loses to the listing
        from carstat.extract.v2.validate import id_share

        return n * (0.25 + 0.75 * id_share(entries))

    best, best_hits, call = items, hits(items), meta.get("data_call")
    url = str(meta.get("final_url") or "")
    others: list[tuple[list[Any], Any]] = []
    for entry in lists if isinstance(lists, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("items"), list):
            others.append((entry["items"], entry.get("call")))
    if res.raw and url and not v2:  # v2 put its other validated lists in data_lists already
        others.extend((g, None) for g in extract_item_groups(res.raw, url))
    for entries, from_call in others:
        n = hits(entries)
        if n > best_hits or (n == best_hits and n and len(entries) < len(best)):
            best, best_hits, call = entries, n, from_call
    if best is items:
        return res
    assert isinstance(res.data, dict)
    meta.pop("data_call", None)
    if isinstance(call, dict):
        meta["data_call"] = call  # only a list a data call answered names that call
    return res.model_copy(update={"data": {**res.data, "items": best}, "meta": meta})


def apply_filters(res: FetchResult, f: Filters, words: set[str] | None = None) -> tuple[FetchResult, str]:
    """Narrow listed items: words softly (kept all if no item names them), ranges strictly.

    `words` defaults to f.words (a browsed category page already stands for the words it was found by).
    """
    items = _items_of(res)
    words = set(f.words) if words is None else words
    if items is None or (not words and not f.has_ranges):
        return res, ""
    assert isinstance(res.data, dict)
    res = res.model_copy(update={"meta": {**res.meta, "items_scraped": len(items)}})
    note = ""
    keep = items
    if words:
        named = [i for i in keep if all(w in str(i).lower() for w in words)]
        if named:
            keep, note = named, f"; kept {len(named)}/{len(items)} items matching {' '.join(sorted(words))}"
        else:
            note = f"; no item mentions {' '.join(sorted(words))}, kept all {len(items)}"
    if f.has_ranges:
        before = len(keep)
        ranged = Filters(**{**f.model_dump(), "words": []})
        keep = [i for i in keep if item_matches(i, ranged)]
        note += f"; {len(keep)}/{before} in {ranged.describe()}"
        if not keep:
            return res.model_copy(update={"status": JobStatus.NO_DATA, "data": None}), note
    return res.model_copy(update={"data": {**res.data, "items": keep}}), note


def _json_total(res: FetchResult) -> FetchResult:
    """An API answer (api-anything) that reports its own total: surface it in the job's stats."""
    if res.status != JobStatus.DONE or res.route not in (Route.CATALOG, Route.LEARN):
        return res
    found = json_total(res.data)
    if not found:
        return res
    note = ", ".join(f"{k}={v}" for k, v in found.items())
    return res.model_copy(update={"meta": {**res.meta, "pagination": f"API reports {note}", **found}})


_VOLATILE = re.compile(r"^(?:utm_\w+|qid|sfid|sid|searchid|search_id|isnavigation|fbclid|gclid|_\w*|ts|t)$", re.I)


def _stable(url: str) -> str:
    """A results address without the per-visit parameters (tracking, search ids)."""
    u = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if not _VOLATILE.match(k)]
    return u._replace(query=urlencode(q, safe="{}[]"), fragment="").geturl()


def template_from(url: str, query: str) -> str | None:
    """The address a search opened at, with the typed words as a placeholder: a template for any query.
    'https://s/results?free=true&query=acme%20550&qId=9' -> 'https://s/results?free=true&query={query}'."""
    q = clean_query(query)
    words = [w.lower() for w in q.split()]
    stable = _stable(url)
    forms = [
        (quote_plus(q), PLACEHOLDER),
        (quote(q), PLACEHOLDER),
        (q, PLACEHOLDER),
        ("/".join(quote_plus(translit(w)) for w in words), "{query_path}"),
        ("-".join(quote_plus(translit(w)) for w in words), "{query_slug}"),
    ]
    low = stable.lower()
    for form, ph in forms:
        i = low.find(form.lower())
        if form and i > len(urlsplit(stable).scheme) + 3:
            return stable[:i] + ph + stable[i + len(form) :]
    return None


def data_call_template(call: dict[str, Any], query: str) -> dict[str, Any]:
    """A page's data call with the words as {query} where they appear (address or body)."""
    q = clean_query(query)
    out = {k: call.get(k) for k in ("url", "method", "post")}
    for k in ("url", "post"):
        v = out.get(k)
        if isinstance(v, str):
            for form in (quote_plus(q), quote(q), q):
                if form and form.lower() in v.lower():
                    i = v.lower().find(form.lower())
                    out[k] = v[:i] + PLACEHOLDER + v[i + len(form) :]
                    break
    out["has_query"] = any(PLACEHOLDER in str(out.get(k) or "") for k in ("url", "post"))
    return out


LEARN_TIMEOUT_S = 90


def example_args(query: str, items: list[Any]) -> list[str]:
    """Three searches that all have answers: the words asked for, their first word alone, and the commonest
    pair of title words among the entries found (another real search on the same site)."""
    words = [w for w in clean_query(query).split() if w]
    out = [" ".join(words)]
    if len(words) > 1:
        out.append(words[0])
    pairs: dict[str, int] = {}
    for i in items:
        title = str(i.get("title") or "") if isinstance(i, dict) else ""
        toks = _TOKEN.findall(title)
        for a, b in itertools.pairwise(toks):
            pair = f"{a} {b}"
            if pair.lower() not in (o.lower() for o in out) and not a.isdigit():
                pairs[pair] = pairs.get(pair, 0) + 1
    out += [p for p, _ in sorted(pairs.items(), key=lambda kv: -kv[1])]
    seen: list[str] = []
    for o in out:
        if o.lower() not in (x.lower() for x in seen):
            seen.append(o)
    return seen[:3]


async def learn_data_call(
    router: Router, domain: str, call: dict[str, Any], query: str, items: list[Any]
) -> str | None:
    """Hand a site's own search call (captured from its page) to api-anything to learn as an op, with three
    example searches made up from this one; the next search on the site goes straight to the op."""
    from carstat.core.models import LearnSpec

    adapter = router.adapters.get(Route.LEARN)
    url = str(call.get("url") or "")
    if adapter is None or not call.get("has_query") or PLACEHOLDER not in url or call.get("post"):
        return None  # learn_site takes an address template: a POST body search stays a browser search
    examples = example_args(query, items)
    if len(examples) < 3:
        return None
    spec = LearnSpec(
        trigger=url.replace(PLACEHOLDER, "{q}"),
        args={"q": examples[0]},
        args2={"q": examples[1]},
        args3={"q": examples[2]},
        op="search",
        description=f"search {domain} by keywords",
    )
    try:
        r = await asyncio.wait_for(
            adapter.run(
                FetchRequest(url=url.replace(PLACEHOLDER, quote_plus(examples[0])), site=domain, learn=spec), None
            ),
            LEARN_TIMEOUT_S,
        )
    except TimeoutError:
        return f"api-anything learn of {spec.trigger} timed out"
    return f"api-anything learn of {spec.trigger} with {examples}: {r.outcome.value} {r.detail or ''}".strip()


def _api_listing(res: FetchResult, f: Filters, label: str) -> FetchResult:
    """An api-anything answer as a listing: its entries become items, narrowed like a page's, with a note
    that says what the op answered (a person reading an empty result sees why)."""
    rows = api_rows(res.data)
    if rows is None:
        note = f"api-anything {label} answered {describe(res.data)}, not a list of entries"
        return res.model_copy(update={"meta": {**res.meta, "site_search": note}})
    res = res.model_copy(update={"data": {"items": rows, "source": "api"}})
    res, how = apply_filters(res, f, set(f.words))
    note = f"api-anything {label}: {len(rows)} entries{how}"
    if not rows:
        res = res.model_copy(update={"status": JobStatus.NO_DATA, "data": None})
    return res.model_copy(update={"meta": {**res.meta, "site_search": note}})


async def _pages(router: Router, req: FetchRequest, res: FetchResult, url: str) -> FetchResult:
    """Follow the listing's next pages (req.max_pages) and add a note on how far it went."""
    from carstat.config import get_settings

    return await paginate(router, req, res, url, max_pages=req.max_pages, cap=get_settings().max_pages_cap)


async def _home(router: Router, req: FetchRequest, domain: str) -> FetchResult:
    return await router.fetch(req.model_copy(update={"url": f"https://{domain}/", "query": None, "selectors": {}}))


_WALL = re.compile(rb"type=[\"']?password|g-recaptcha|h-captcha|cf-turnstile|data-sitekey", re.I)


def named_left(res: FetchResult, words: set[str]) -> int:
    """Entries on a page that name every one of `words`."""
    return sum(item_matches(i, Filters(words=sorted(words))) for i in _items_of(res) or [])


def _same_place(url: str) -> str:
    """An address without its default port and closing slash (https://x:443/a/ is https://x/a)."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.port and (parts.scheme, parts.port) not in (("https", 443), ("http", 80)):
        host += f":{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path.rstrip("/"), parts.query, ""))


def _mostly_named(hits: int, total: int) -> bool:
    """A search result that answers the words: at least one entry names them, and not a stray one among
    many that don't (a 'wanted' or news page where one entry happens to use the word)."""
    return hits >= 1 and hits * 3 >= total


def _listing(res: FetchResult, url: str, home: FetchResult | None, min_items: int = 2) -> bool:
    """A page that lists entries: not the front page, not a sign-in or captcha wall."""
    items = _items_of(res)
    if res.status != JobStatus.DONE or landed_on_home(res, url, home) or items is None or len(items) < min_items:
        return False
    return len(items) >= 3 or not (res.raw and _WALL.search(res.raw[:400_000]))


def top_sections(page: str | bytes, base_url: str, limit: int = 6) -> list[str]:
    """The home page's one-segment section links (/used-cars/, /news/, /renting), page order, no utility."""
    try:
        doc = lxml_html.fromstring(decode_html(page))
    except (ValueError, etree.ParserError):
        return []
    host = urlsplit(base_url).hostname
    out: list[str] = []
    for a in doc.iter("a"):
        url = urljoin(base_url, (a.get("href") or "").strip()).split("#")[0].split("?")[0]
        u = urlsplit(url)
        segs = [p for p in u.path.split("/") if p]
        if u.hostname != host or len(segs) != 1 or is_utility(segs) or _DETAIL_ID.search(u.path) or url in out:
            continue
        out.append(url)
    return out[:limit]


def record_links(page: str | bytes, base_url: str) -> int:
    """How many distinct same-site links to single records (an id in the address) the page has."""
    from carstat.extract.v2.validate import has_entry_id

    try:
        doc = lxml_html.fromstring(decode_html(page))
    except (ValueError, etree.ParserError):
        return 0
    host = urlsplit(base_url).hostname
    found = set()
    for a in doc.iter("a"):
        url = urljoin(base_url, (a.get("href") or "").strip()).split("#")[0]
        if urlsplit(url).hostname == host and has_entry_id(url):
            found.add(url)
    return len(found)


def guess_paths(page: str | bytes, base_url: str, words: list[str], limit: int = 3) -> list[str]:
    """Listing URLs built the way the site builds its own: <section>/<word>/<word> (e.g. /shop/acme/550).

    Sections come from the home page: the most common first path segment among its non-entry links
    (/obiavi/..., /catalog/...). Within it, the sub-sections the page links most deeply into come first
    (a big category has many links under it; "post an ad" has one), page order breaks ties. Utility pages
    (account, post an ad, help, a company's own page) are never a section. Only tried when nothing on the
    page links to the words.
    """
    text = decode_html(page)
    try:
        doc = lxml_html.fromstring(text)
    except (ValueError, etree.ParserError):
        return []
    host = urlsplit(base_url).hostname
    entries = {i.get("url") for i in extract_items(text, base_url) if isinstance(i, dict)}
    multi: list[list[str]] = []
    under: dict[tuple[str, str], int] = {}  # (section, sub) -> links at or below it
    for a in doc.iter("a"):
        url = urljoin(base_url, (a.get("href") or "").strip()).split("#")[0].split("?")[0]
        u = urlsplit(url)
        segs = [p for p in u.path.split("/") if p]
        if u.hostname != host or len(segs) < 2 or url in entries or _DETAIL_ID.search(u.path) or is_utility(segs):
            continue
        key = (segs[0], segs[1])
        under[key] = under.get(key, 0) + 1
        if len(segs) == 2:
            multi.append(segs)
    if not multi:
        return []
    counts: dict[str, int] = {}
    for p in multi:
        counts[p[0]] = counts.get(p[0], 0) + 1
    top = max(counts, key=lambda k: counts[k])
    if counts[top] < 2:
        return []
    subs: list[str] = []
    for p in multi:
        if p[0] == top and p[1] not in subs:
            subs.append(p[1])
    subs.sort(key=lambda sub: -under.get((top, sub), 0))  # stable: page order breaks ties
    slug = "/".join(quote_plus(w) for w in words)
    return [f"https://{host}/{top}/{sub}/{slug}" for sub in subs[:limit]]


async def fetch(router: Router, req: FetchRequest) -> tuple[FetchResult, str | None]:
    """Run a request (site+query search, or a url) and check the result before it can be stored.

    The validation gate (carstat.quality.checks) runs on every listing: items that don't match the query are
    dropped, and a page where too few match, or whose count disagrees with the count the site shows, ends
    NEEDS_REVIEW. A search route learned on the way (search page, form page, listing path) is saved on the
    site profile only when the result passed the checks.
    """
    from carstat.config import get_settings
    from carstat.quality.checks import check

    learned: dict[str, Any] = {}
    res, url = await _search(router, req, learned)
    if res.status != JobStatus.DONE or not (wants_site_search(req) or req.filters is not None):
        return res, url  # a plain URL without filters is what the caller asked for: nothing to check it against
    domain = req.site.removeprefix("www.").strip("/") if wants_site_search(req) and req.site else res.domain
    profile = await router.profiles.get(domain) if domain else None
    f = merge(parse(clean_query(req.query)), req.filters) if wants_site_search(req) and req.query else req.filters
    s = get_settings()
    res, report = check(
        res,
        f,
        min_match_rate=s.min_match_rate,
        count_tolerance=s.count_tolerance,
        skip=set(profile.skip_checks) if profile else set(),
    )
    if report.ok and learned and domain:
        await _save(router, domain, **learned)
        call = learned.get("data_call")
        if isinstance(call, dict) and not (profile and profile.data_call == call):
            note = await learn_data_call(router, domain, call, clean_query(req.query or ""), _items_of(res) or [])
            if note:
                res = res.model_copy(update={"meta": {**res.meta, "api_learn": note}})
    elif learned:
        log.warning("route not saved: the result failed the checks", extra={"site": domain, **learned})
        res = res.model_copy(update={"meta": {**res.meta, "learned_route": learned}})  # saved if a person approves
    return res, url


async def _search(router: Router, req: FetchRequest, learned: dict[str, Any]) -> tuple[FetchResult, str | None]:
    """Run a site+query request.

    The query is split into words and filters (year/price ranges, see discovery.query); then:
    1. api-anything (catalog/learn), once.
    2. the site's search page (saved/found template) for the words, unless the site is known to bounce it.
    3. the site's own links that name the words (category/brand/topic pages), up to two hops.
    4. listing paths built like the site's own (<section>/<word>/<word>).
    The listing found is followed through its pages, then narrowed by the words and filters.
    A search that comes back as the front page is never reported as done.
    Returns (result, page used or None). ESCALATE bubbles up so the browser pool resolves again.
    """
    if not wants_site_search(req):
        res = await router.fetch(req)
        if req.url and res.raw is not None and res.route is not None and res.route >= Route.HTTP:
            res = await _pages(router, req, res, req.url)
            if req.filters is not None:
                res, how = apply_filters(res, req.filters)
                if how:
                    res = res.model_copy(update={"meta": {**res.meta, "filters": how.lstrip("; ")}})
        return _json_total(res), None
    assert req.site and req.query
    f = merge(parse(clean_query(req.query)), req.filters)
    words = f.text or " ".join(f.words) or clean_query(req.query)
    # api-anything first; a miss here says nothing about the site's pages, so it isn't recorded
    first = await router.fetch(req.model_copy(update={"query": words, "record_failure": False}))
    if first.status in (JobStatus.DONE, JobStatus.ESCALATE):
        aa_meta = first.meta.get("apianything")
        aa: dict[str, Any] = aa_meta if isinstance(aa_meta, dict) else {}
        key = f"api:{aa.get('site') or ''}:{aa.get('op') or ''}"
        res = _json_total(first.model_copy(update={"meta": {**first.meta, "route_key": key}}))
        if res.status == JobStatus.DONE:
            res = _api_listing(res, f, f"{aa.get('site') or '?'}.{aa.get('op') or '?'}")
        return res, None
    domain = req.site.removeprefix("www.").strip("/")
    # the catalog already had its turn; browser pages keep the JSON their own data calls answer
    page_req = req.model_copy(update={"query": None, "capture_json": True})
    attempts = list(first.attempts)
    notes: list[str] = [f"looking for {f.describe()}"] if f.has_ranges else []
    profile = await router.profiles.get(domain)
    template = profile.search_url if profile and not profile.search_url_unusable else None
    home: FetchResult | None = None
    route: dict[str, str] = {}  # route_key (which way the listing was found) and the browsed page, for the checks

    def done(res: FetchResult, url: str | None, note: str) -> tuple[FetchResult, str | None]:
        merged = attempts + list(res.attempts)
        full = "; ".join([*notes, note]) if notes else note
        return res.model_copy(update={"attempts": merged, "meta": {**res.meta, "site_search": full, **route}}), url

    async def finish(res: FetchResult, url: str, note: str, words_left: set[str]) -> tuple[FetchResult, str | None]:
        call = res.meta.get("data_call")
        if isinstance(call, dict) and call.get("url"):
            # the entries came from the page's own data call: the site's search API, kept for the profile
            learned["data_call"] = data_call_template(call, words)
            note += f"; entries from the page's data call {str(call['url'])[:120]}"
        res, how = apply_filters(await _pages(router, page_req, res, url), f, words_left)
        return done(res, url, note + how)

    started = time.monotonic()

    async def fetch_page(r: FetchRequest) -> FetchResult:
        if time.monotonic() - started > SEARCH_BUDGET_S:
            # a slow site (pages timing out, server errors) ends the search instead of the caller's clock
            over = f"the search ran over its {SEARCH_BUDGET_S} s budget"
            if over not in notes:
                notes.append(over)
            return FetchResult(status=JobStatus.NO_DATA, attempts=[], meta={"final_url": r.url})
        return by_content(await router.fetch(r), list(f.words))

    typed: set[str] = set()

    async def via_box(page_url: str) -> tuple[FetchResult, str | None] | None:
        """Type the words into the page's search box in a browser, as a person would; the address the results
        open at becomes the site's search template ({query} where the words were)."""
        if page_url in typed or req.max_route < Route.BROWSER or Route.BROWSER not in router.adapters:
            return None
        typed.add(page_url)
        res = await fetch_page(
            page_req.model_copy(update={"url": page_url, "type_query": words, "start_route": Route.BROWSER})
        )
        if res.status == JobStatus.ESCALATE:
            return res.model_copy(update={"attempts": attempts + list(res.attempts)}), None
        final = str(res.meta.get("final_url") or "")
        items = _items_of(res) or []
        hits = sum(item_matches(i, Filters(words=f.words)) for i in items)
        moved = bool(final) and _same_place(final) != _same_place(page_url)
        if res.status != JobStatus.DONE or not moved or not _mostly_named(hits, len(items)):
            attempts.extend(res.attempts)
            why = "no search box" if not moved else f"{hits}/{len(items)} entries name the words"
            notes.append(f"typing into the search box on {page_url} gave no listing ({why})")
            return None
        tpl = template_from(final, words)
        if tpl:
            learned.update(search_url=tpl, search_url_unusable=False)
            route["route_key"] = f"search_url:{tpl}"
        else:
            route["route_key"] = f"typed:{page_url}"
        return await finish(res, final, f"typed into the search box on {page_url}: {final}", set(f.words))

    async def via_sections(h: FetchResult, base: str) -> tuple[FetchResult, str | None] | None:
        best: tuple[int, str, FetchResult] | None = None
        for url in top_sections(h.raw or b"", base):
            res = await fetch_page(page_req.model_copy(update={"url": url}))
            if res.status == JobStatus.ESCALATE:
                continue
            final = str(res.meta.get("final_url") or url)
            n = record_links(res.raw or b"", final) if res.status == JobStatus.DONE else 0
            if n >= 6 and (best is None or n > best[0]):
                best = (n, final, res)
        if best is None:
            return None
        _, sec_url, sec = best
        want = f.words
        toks = _tokens(words)
        full = set(toks)
        slug = "/".join(quote_plus(translit(w)) for w in toks)
        sec_path = urlsplit(sec_url).path.strip("/")
        queue: list[tuple[str, set[str]]] = list(find_query_links(sec.raw or b"", sec_url, words)[:3])
        queue += [(f"https://{domain}/{sec_path}/{slug}/", full), (f"https://{domain}/{slug}/{sec_path}/", full)]
        seen: set[str] = set()
        partial: tuple[int, str, FetchResult] | None = None  # the best page that names only some words
        for depth in range(2):
            nxt: list[tuple[str, set[str]]] = []
            for url, hit in queue:
                if url in seen:
                    continue
                seen.add(url)
                res = await fetch_page(page_req.model_copy(update={"url": url}))
                if res.status != JobStatus.DONE or not _listing(res, url, home, 3):
                    continue
                final = str(res.meta.get("final_url") or url)
                items = _items_of(res) or []
                n = sum(item_matches(i, Filters(words=want)) for i in items)
                if hit >= full and _mostly_named(n, len(items)):
                    route.update(route_key="browse", browsed_url=final)
                    return await finish(res, final, f"listing section {sec_url} -> {final}", set(want))
                if n and (partial is None or n > partial[0]):
                    partial = (n, final, res)
                if depth == 0 and not hit >= full:
                    # a make's page (/acme/used/): its links naming the rest, and the site's own path with the
                    # missing words put after the word it stands for (/acme/550/used/)
                    nxt += [
                        (u, h | hit) for u, h in find_query_links(res.raw or b"", final, words)[:3] if h | hit >= full
                    ]
                    segs = [p for p in urlsplit(final).path.split("/") if p]
                    missing = [quote_plus(translit(w)) for w in toks if w not in hit]
                    for k, seg in enumerate(segs):
                        if any(_named(w, {seg.lower()}) for w in hit):
                            path = "/".join([*segs[: k + 1], *missing, *segs[k + 1 :]])
                            nxt.append((f"https://{domain}/{path}/", full))
                            break
            queue = nxt
        if partial is not None:  # a page for some of the words: narrowed to the entries naming the rest
            _, final, res = partial
            route.update(route_key="browse", browsed_url=final)
            return await finish(res, final, f"listing section {sec_url} -> {final} (narrowed)", set(want))
        notes.append(f"the records section {sec_url} had no page naming {' '.join(_tokens(words))}")
        return None

    async def get_home() -> FetchResult:
        nonlocal home
        if home is None:
            home = await _home(router, req, domain)
            attempts.extend(home.attempts)
        return home

    submitted: set[str] = set()

    async def via_form(src: FetchResult, src_url: str, rich_only: bool) -> tuple[FetchResult, str | None] | None:
        """Fill the site's own form on `src` (lists, year/price fields, text box), submit, keep a listing."""
        if src.status != JobStatus.DONE or not src.raw:
            return None
        page_url = str(src.meta.get("final_url") or src_url)
        filled = best_fill(read_forms(src.raw, page_url), f)
        if filled is None or (rich_only and not (filled.listed or filled.ranges)):
            return None
        url, post = filled.request()
        key = f"{url} {post.fields}"
        if key in submitted:  # this very form and fill already gave no listing in this run
            return None
        submitted.add(key)
        res = await fetch_page(page_req.model_copy(update={"url": url, "form": post}))
        if res.status == JobStatus.ESCALATE:
            return res.model_copy(update={"attempts": attempts + list(res.attempts)}), None
        items = _items_of(res) or []
        hits = sum(item_matches(i, Filters(words=filled.placed)) for i in items)
        if not _listing(res, url, home, 1) or not _mostly_named(hits, len(items)):
            attempts.extend(res.attempts)
            notes.append(f"the form on {page_url} gave no matching listing ({hits}/{len(items)} items name the words)")
            return None
        final = str(res.meta.get("final_url") or url)
        took = ", ".join([*(["words " + " ".join(filled.placed)] if filled.placed else []), *filled.ranges])
        reusable = final if (post.method == "get" or final != url) else None  # a POST endpoint can't be re-opened
        route["route_key"] = f"form:{src_url}"
        got = await finish(res, final, f"form on {page_url} ({took})", set(f.words))
        return got[0], reusable

    # -- 1. a form that worked on this site before; one that only takes free text waits for step 3's links
    saved_src: FetchResult | None = None
    if profile and profile.search_form_page:
        saved_src = await fetch_page(page_req.model_copy(update={"url": profile.search_form_page}))
        if saved_src.status == JobStatus.ESCALATE:
            return saved_src.model_copy(update={"attempts": attempts + list(saved_src.attempts)}), None
        attempts.extend(saved_src.attempts)
        if got := await via_form(saved_src, profile.search_form_page, rich_only=True):
            return got

    # -- 2. search page
    if not template and not (profile and profile.search_url_unusable):
        h = await get_home()
        if h.status == JobStatus.ESCALATE:
            return h.model_copy(update={"attempts": list(attempts)}), None
        if h.status == JobStatus.DONE and h.raw:
            template = find_search_template(h.raw, str(h.meta.get("final_url") or f"https://{domain}/"))
            if template:
                learned["search_url"] = template  # saved only if the results pass the checks
    if template:
        url = apply(template, words)
        res = await fetch_page(page_req.model_copy(update={"url": url}))
        if res.status == JobStatus.ESCALATE:
            return res.model_copy(update={"attempts": attempts + list(res.attempts)}), None
        if (
            res.status == JobStatus.DONE
            and not any(item_matches(i, Filters(words=f.words)) for i in _items_of(res) or [])
            and res.route == Route.HTTP
            and req.max_route >= Route.BROWSER
            and Route.BROWSER in router.adapters
        ):
            # a results page whose entries the page's script loads (a JS app around a text-heavy shell): the
            # HTML route saw text but no entry that names the words (none, or menu/account links), a browser
            # renders them
            rendered = await fetch_page(page_req.model_copy(update={"url": url, "start_route": Route.BROWSER}))
            if rendered.status == JobStatus.ESCALATE:
                return rendered.model_copy(update={"attempts": attempts + list(res.attempts + rendered.attempts)}), None
            if rendered.status == JobStatus.DONE and any(
                item_matches(i, Filters(words=f.words)) for i in _items_of(rendered) or []
            ):
                attempts.extend(res.attempts)
                res = rendered
            else:
                attempts.extend(rendered.attempts)
        if res.status == JobStatus.DONE and not landed_on_home(res, url, home):
            route["route_key"] = f"search_url:{template}"
            return await finish(res, url, url, set(f.words))
        attempts.extend(res.attempts)
        if res.status == JobStatus.DONE:  # bounced to the front page (e.g. a search box behind a bot check)
            notes.append(f"search page {url} returned the home page")
            learned.pop("search_url", None)
            await _save(router, domain, search_url_unusable=True)

    # -- 3. the site's own links that name the words
    h = await get_home()
    if h.status == JobStatus.ESCALATE:
        return h.model_copy(update={"attempts": list(attempts)}), None
    fresh = h.status == JobStatus.DONE and h.raw and not (profile and profile.search_form_page)
    if fresh and (got := await via_form(h, f"https://{domain}/", rich_only=True)):
        return got
    if h.status == JobStatus.DONE and h.raw:
        page, base = h, str(h.meta.get("final_url") or f"https://{domain}/")
        remaining = set(_tokens(words))
        used: str | None = None
        for _hop in range(2):
            links = [(u, hit) for u, hit in find_query_links(page.raw or b"", base, " ".join(remaining)) if u != used]
            if not links:
                break
            url, hit = links[0]
            res = await fetch_page(page_req.model_copy(update={"url": url}))
            if res.status == JobStatus.ESCALATE:
                return res.model_copy(update={"attempts": attempts + list(res.attempts)}), None
            if not _listing(res, url, home):
                attempts.extend(res.attempts)
                break
            if used is not None:  # an earlier hop's page is replaced by a narrower one
                attempts.extend(page.attempts)
            page, base, used, remaining = res, str(res.meta.get("final_url") or url), url, remaining - hit
            if not remaining:
                break
        if used is not None and remaining:
            # the narrower page is often the browsed path + the words left (/makes/acme -> /makes/acme/540)
            def named(r: FetchResult) -> int:
                return sum(item_matches(i, Filters(words=f.words)) for i in _items_of(r) or [])

            deeper = (
                used.rstrip("/")
                + "/"
                + "/".join(quote_plus(translit(w)) for w in sorted(remaining, key=words.lower().find))
            )
            res = await fetch_page(page_req.model_copy(update={"url": deeper}))
            if res.status == JobStatus.ESCALATE:
                return res.model_copy(update={"attempts": attempts + list(res.attempts)}), None
            if _listing(res, deeper, home, 1) and named(res) > named(page):
                attempts.extend(page.attempts)
                page, used, remaining = res, deeper, set()
            else:
                attempts.extend(res.attempts)
                n_items = len(_items_of(res) or [])
                notes.append(
                    f"narrower page {deeper} not used ({res.status.value}, {n_items} items, {named(res)} name "
                    f"{' '.join(f.words)}; {named(page)} on the browsed page)"
                )
        if (
            used is not None
            and remaining
            and not _mostly_named(named_left(page, remaining), len(_items_of(page) or []))
        ):
            # The browsed page stands for some words only, and few of its entries name the rest (a make's page
            # with 1 of 35 entries naming the model): the site's own search form is likely to do better.
            for link in search_page_links(h.raw, str(h.meta.get("final_url") or f"https://{domain}/")):
                src = await fetch_page(page_req.model_copy(update={"url": link}))
                if src.status == JobStatus.ESCALATE:
                    return src.model_copy(update={"attempts": attempts + list(src.attempts)}), None
                attempts.extend(src.attempts)
                if got := await via_form(src, link, rich_only=False):
                    if got[0].status in (JobStatus.DONE, JobStatus.NO_DATA):
                        learned["search_form_page"] = link
                    return got
            if got := await via_box(f"https://{domain}/"):
                return got
            notes.append(f"few entries on {used} name {' '.join(sorted(remaining))} and no search form did better")
        if used is not None:
            if saved_src is not None:  # the site's own category pages answer: a free-text side form isn't needed
                await _save(router, domain, search_form_page=None)
            route |= {"route_key": "browse", "browsed_url": used}
            return await finish(page, used, f"browsed {used}", remaining)

        # the site's own search page (its "search" link): read its form. After browsing: a category page
        # that names the words is stronger evidence than a keyword box on a side page ("wanted" ads etc.)
        if saved_src is not None and profile and profile.search_form_page:
            if got := await via_form(saved_src, profile.search_form_page, rich_only=False):
                return got
            # no listing that answers the words: the next search looks for the site's form afresh
            await _save(router, domain, search_form_page=None)
        else:
            for link in search_page_links(h.raw, str(h.meta.get("final_url") or f"https://{domain}/")):
                src = await fetch_page(page_req.model_copy(update={"url": link}))
                if src.status == JobStatus.ESCALATE:
                    return src.model_copy(update={"attempts": attempts + list(src.attempts)}), None
                attempts.extend(src.attempts)
                if got := await via_form(src, link, rich_only=False):
                    if got[0].status in (JobStatus.DONE, JobStatus.NO_DATA):
                        learned["search_form_page"] = link  # saved only if the results pass the checks
                    return got

        # -- 4. listing paths built like the site's own
        slugs = [translit(w) for w in _tokens(words)]
        for url in guess_paths(h.raw, base, slugs):
            res = await fetch_page(page_req.model_copy(update={"url": url}))
            if res.status == JobStatus.ESCALATE:
                return res.model_copy(update={"attempts": attempts + list(res.attempts)}), None
            attempts.extend(res.attempts)
            items = _items_of(res) or []
            if _listing(res, url, home, 1) and any(item_matches(i, Filters(words=f.words)) for i in items):
                attempts[-len(res.attempts) :] = []  # finish() adds them back
                tpl = url[: -len("/".join(quote_plus(w) for w in slugs))] + "{query_path}"
                learned.update(search_url=tpl, search_url_unusable=False)
                route |= {"route_key": f"search_url:{tpl}", "browsed_url": url}
                return await finish(res, url, f"listing {url}", set(f.words))

        # -- 4b. the section of the site that lists records (/used-cars/ among /news/, /finder/, /renting):
        # the one whose page links the most single records; there, the links naming the words, two levels
        # deep (make, then model), or the section path with the words around it
        if get_settings().section_discovery and (got := await via_sections(h, base)):
            return got

        # -- 5. the site's search box, typed into in a browser (a box the page's script builds or submits)
        if got := await via_box(str(h.meta.get("final_url") or f"https://{domain}/")):
            return got
        # -- 6. extraction v2: ask the model which address lists the words (one call), keep what works
        if get_settings().extract_engine == "v2":
            from carstat.extract.v2.navigate import listing_urls

            home_url = str(h.meta.get("final_url") or f"https://{domain}/")
            urls, model_tpl, how = await listing_urls(h.raw, home_url, words, profile)
            tries: list[tuple[str, str | None]] = [(apply(model_tpl, words), model_tpl)] if model_tpl else []
            tries += [(u, None) for u in urls]
            for cand, from_tpl in tries:
                res = await fetch_page(page_req.model_copy(update={"url": cand}))
                if res.status == JobStatus.ESCALATE:
                    return res.model_copy(update={"attempts": attempts + list(res.attempts)}), None
                items = _items_of(res) or []
                if _listing(res, cand, home, 1) and any(item_matches(i, Filters(words=f.words)) for i in items):
                    final = str(res.meta.get("final_url") or cand)
                    learned_tpl = from_tpl or template_from(final, words)
                    if learned_tpl:
                        learned.update(search_url=learned_tpl, search_url_unusable=False)
                        route["route_key"] = f"search_url:{learned_tpl}"
                    else:
                        route |= {"route_key": "browse", "browsed_url": final}
                    return await finish(res, final, f"the model named {cand}", set(f.words))
                attempts.extend(res.attempts)
            if tries or how != "model off":
                notes.append(f"the model's addresses gave no listing ({how if isinstance(how, str) else len(tries)})")
        notes.append(f"no link on https://{domain}/ names {' '.join(_tokens(words))}")
    elif h.status != JobStatus.DONE:
        notes.append(f"home page of {domain} could not be fetched ({h.status.value})")

    hint = f'set a search or listing page: PATCH /v1/sites/{domain} {{"search_url": "https://{domain}/...{{query}}"}}'
    wall = wall_note(h.attempts)
    if wall:
        hint = wall  # a search page on a walled site is behind the same wall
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


def wall_note(attempts: list[Attempt]) -> str | None:
    """Why a site stayed behind its bot wall, and what would get past it (None: no wall was seen)."""
    blocked = [a for a in attempts if a.outcome == Outcome.BLOCKED]
    if not blocked:
        return None
    why = blocked[-1].detail or "bot wall"
    stealth = [a for a in attempts if a.route == Route.STEALTH]
    if any(a.outcome == Outcome.SKIPPED and "max_route" in a.detail for a in stealth):
        return f"blocked ({why}); the stealth rung is above this request's max_route: allow max_route=stealth"
    if any(a.outcome == Outcome.SKIPPED and "disabled" in a.detail for a in stealth):
        return f"blocked ({why}); the stealth rung is disabled on this worker"
    if any(a.outcome not in (Outcome.SKIPPED, Outcome.OK) for a in stealth):
        return f"blocked ({why}), still blocked after stealth: needs a person, a proxy (CARSTAT_PROXY) or cookies"
    return f"blocked ({why})"


async def _save(router: Router, domain: str, **changes: Any) -> None:
    profile = await router.profiles.get(domain)
    if profile is None:
        from carstat.core.router.profiles import SiteProfile

        profile = SiteProfile(domain=domain)
    for k, v in changes.items():
        setattr(profile, k, v)
    await router.profiles.put(profile)
    log.info("site search profile updated", extra={"site": domain, **changes})
