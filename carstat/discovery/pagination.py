"""Follow a listing's next pages and merge their items into one result.

Universal evidence for "the next page", read from the page itself:
  1. <link rel="next"> / <a rel="next">
  2. a link whose text, aria-label, title or class says next (next, next page, arrows like &raquo;)
  3. inside a pagination block (class/id/role with pag/nav), the link numbered current page + 1
How many pages there are is read from page 1 too (highest page number in the pager or a "last" link,
"page 1 of N", or "N results" / items per page); max_pages=0 scrapes them all, up to a cap.
Only same-host links, never a page already seen. Every page goes through the normal router ladder, so
rate limits, warm browsers and block handling apply per page. Stops at max_pages, on a page that fails,
bounces to the front page, repeats a page, or adds no new items.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

from lxml import etree
from lxml import html as lxml_html

from carstat.core.models import FetchRequest, FetchResult, JobStatus
from carstat.core.router import Router

log = logging.getLogger("carstat.pagination")

_NEXT_TEXT = re.compile(
    r"^\s*(?:next(?:\s+page)?|more\s+results|older(?:\s+posts)?|[\u203a\u00bb\u2192>]+|next\s*[\u203a\u00bb\u2192>]+)\s*$",
    re.I,
)
_NEXT_MARK = re.compile(r"(?:^|[\s_-])(?:next|pag(?:ination)?[-_]?next|nnext)(?:$|[\s_-])", re.I)
_PAGER = re.compile(r"pag|navigation|pager|nav-links", re.I)
_PAGE_IN_PATH = re.compile(r"/(?:page|p|pg)[/-]?(\d+)/?$", re.I)
_PAGE_PARAMS = ("page", "p", "pg", "pagenum", "page_num", "cstart", "paged")


def _page_number(url: str) -> int:
    u = urlsplit(url)
    if m := _PAGE_IN_PATH.search(u.path):
        return int(m.group(1))
    for k, v in parse_qsl(u.query):
        if k.lower() in _PAGE_PARAMS and v.isdigit():
            return int(v)
    return 1


def find_next_page(page: str | bytes, base_url: str, seen: set[str] | None = None) -> str | None:
    text = page.decode("utf-8", "replace") if isinstance(page, bytes) else page
    try:
        doc = lxml_html.fromstring(text)
    except (ValueError, etree.ParserError):
        return None
    host = urlsplit(base_url).hostname
    seen = (seen or set()) | {base_url.split("#")[0]}

    def ok(href: str | None) -> str | None:
        href = (href or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            return None
        url = urljoin(base_url, href).split("#")[0]
        return url if urlsplit(url).hostname == host and url not in seen else None

    for el in doc.iter("link", "a"):
        if "next" in (el.get("rel") or "").lower().split() and (url := ok(el.get("href"))):
            return url
    for a in doc.iter("a"):
        label = " ".join(filter(None, [a.text_content(), a.get("aria-label"), a.get("title")]))
        marks = " ".join(filter(None, [a.get("class"), a.get("id")] + [c.get("class") for c in a.iter("span", "i")]))
        if (_NEXT_TEXT.match(a.text_content() or "") or _NEXT_TEXT.match(label) or _NEXT_MARK.search(marks)) and (
            url := ok(a.get("href"))
        ):
            return url
    want = str(_page_number(base_url) + 1)
    for a in doc.iter("a"):
        if (a.text_content() or "").strip() != want:
            continue
        box = " ".join(
            filter(
                None, [x.get("class") or "" for x in a.iterancestors()] + [x.get("id") or "" for x in a.iterancestors()]
            )
        )
        if (_PAGER.search(box) or _page_number(urljoin(base_url, a.get("href") or "")) == int(want)) and (
            url := ok(a.get("href"))
        ):
            return url
    return None


_PAGE_OF = re.compile(r"\bpage\s*\d+\s*(?:of|/)\s*(\d[\d,]*)", re.I)
_RESULTS = re.compile(
    r"(?:\bof\s+(\d[\d,. ]*\d|\d)\b"
    r"|(\d[\d,. ]*\d|\d)\s+(?:results|items|listings|matches|products|records|entries|found))",
    re.I,
)
_LAST = re.compile(r"^\s*(?:last(?:\s+page)?|[\u00bb\u203a]{2}|>>)\s*$", re.I)
_JSON_TOTAL_PAGES = ("total_pages", "totalpages", "pagecount", "page_count", "last_page", "lastpage", "pages")
_JSON_TOTAL = ("total", "total_count", "totalcount", "totalresults", "total_results", "count", "hits", "nbhits")


def _num(s: str) -> int | None:
    digits = re.sub(r"[,. ]", "", s)
    return int(digits) if digits.isdigit() and len(digits) < 9 else None


def detect_total_pages(page: str | bytes, base_url: str, per_page: int | None = None) -> tuple[int | None, str]:
    """How many pages the listing has, read from page 1. Returns (pages or None, which evidence)."""
    text = page.decode("utf-8", "replace") if isinstance(page, bytes) else page
    try:
        doc = lxml_html.fromstring(text)
    except (ValueError, etree.ParserError):
        return None, ""
    host = urlsplit(base_url).hostname
    best = 0
    for a in doc.iter("a"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:")):
            continue
        url = urljoin(base_url, href)
        if urlsplit(url).hostname != host:
            continue
        label = (a.text_content() or "").strip()
        n_url = _page_number(url)
        box = " ".join(x.get("class") or x.get("id") or "" for x in a.iterancestors())
        in_pager = bool(_PAGER.search(box))
        if label.isdigit() and in_pager:
            best = max(best, int(label))
        if n_url > 1 and (in_pager or _LAST.match(label) or label.isdigit()):
            best = max(best, n_url)
    if best > 1:
        return best, "pager"
    body = " ".join(doc.text_content().split())
    m = _PAGE_OF.search(body)
    if m and (n := _num(m.group(1))) and n > 1:
        return n, "page x of y"
    if per_page:
        for m in _RESULTS.finditer(body):
            total = _num(m.group(1) or m.group(2) or "")
            if total and total > per_page:
                return -(-total // per_page), f"{total} results / {per_page} per page"
    return None, ""


def json_total(data: Any) -> dict[str, int]:
    """total / count / total_pages fields a JSON API reports at its top level (or one level down)."""
    found: dict[str, int] = {}
    for obj in [data, *(v for v in data.values() if isinstance(v, dict))] if isinstance(data, dict) else []:
        for k, v in obj.items():
            key = str(k).lower()
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                if key in _JSON_TOTAL_PAGES:
                    found.setdefault("total_pages", v)
                elif key in _JSON_TOTAL:
                    found.setdefault("total", v)
    return found


def page_url(url: str, n: int, raw: bytes | str = b"") -> str:
    """The URL of page n when the page shows how many pages there are but links them only by script
    (buttons): the page's own page parameter if any link uses one, else ?page=n."""
    u = urlsplit(url)
    if _PAGE_IN_PATH.search(u.path):
        return u._replace(path=_PAGE_IN_PATH.sub(lambda m: m.group(0).replace(m.group(1), str(n)), u.path)).geturl()
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    found = re.search(r"[?&;](" + "|".join(_PAGE_PARAMS) + r")=\d+", text, re.I)
    name = found.group(1) if found else "page"
    q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if k.lower() != name.lower()]
    return u._replace(query=urlencode([*q, (name, str(n))])).geturl()


def keep_query(nxt: str, base: str) -> str:
    """A pager link on the same path that drops the search's own parameters (/results/?page=2 after
    /results/?keyword=x) lists everything: put the missing ones back."""
    n, b = urlsplit(nxt), urlsplit(base)
    if n.netloc != b.netloc or n.path.rstrip("/") != b.path.rstrip("/"):
        return nxt
    have = {k.lower() for k, _ in parse_qsl(n.query, keep_blank_values=True)}
    pages = {p.lower() for p in _PAGE_PARAMS}
    lost = [(k, v) for k, v in parse_qsl(b.query) if k.lower() not in have and k.lower() not in pages and v]
    if not lost:
        return nxt
    return n._replace(query=urlencode([*parse_qsl(n.query, keep_blank_values=True), *lost])).geturl()


def _items(res: FetchResult) -> list[Any] | None:
    data = res.data if isinstance(res.data, dict) else None
    items = data.get("items") if data else None
    return items if isinstance(items, list) else None


def _key(item: Any) -> str:
    return str(item.get("url") or item.get("id") or item) if isinstance(item, dict) else str(item)


def _shape(item: Any) -> str:
    """What kind of entry: the first path word of its link (/offer-123-x -> 'offer'), '-' without a link."""
    url = item.get("url") if isinstance(item, dict) else None
    if not url:
        return "-"
    seg = next((p for p in urlsplit(str(url)).path.split("/") if p), "")
    return re.sub(r"[-_]?\d.*$", "", seg).lower()


async def paginate(
    router: Router,
    req: FetchRequest,
    first: FetchResult,
    url: str,
    *,
    max_pages: int,
    cap: int = 100,
    keep: Callable[[list[Any]], list[Any]] | None = None,
) -> FetchResult:
    """Fetch the further pages after `first` and merge their items into it.

    max_pages=0 means all: the total detected on page 1 (or, if none is shown, every next page), never more
    than `cap`. A positive max_pages is a fixed limit.
    """
    items = _items(first)
    if first.status != JobStatus.DONE or items is None or not first.raw:
        return first
    assert isinstance(first.data, dict)
    total, evidence = detect_total_pages(first.raw, str(first.meta.get("final_url") or url), len(items) or None)
    found = f"site shows {total} pages ({evidence}); " if total else ""
    auto = max_pages == 0
    # a pager shows only a window of page numbers (1 2 3 ... next): its highest number is a floor, so in
    # "all" mode keep following real next links past it; "page x of y" and result counts are exact
    floor = evidence == "pager"
    if auto:
        max_pages = cap if floor or not total else min(total, cap)
        if total and total > cap:
            found += f"capped at {cap} (CARSTAT_MAX_PAGES_CAP); "
    if max_pages <= 1:
        if not total:
            return first
        return first.model_copy(
            update={
                "meta": {
                    **first.meta,
                    "total_pages": total,
                    "pages_complete": total <= 1,
                    "pagination": f"{found}scraped 1 page (max_pages=1)",
                }
            }
        )
    merged = list(items)
    keys = {_key(i) for i in merged}
    attempts = list(first.attempts)
    pages = [url]
    seen = {url, str(first.meta.get("final_url") or url)}
    page, base = first, str(first.meta.get("final_url") or url)
    stop = "no next page"
    complete = True  # every page of the listing was read (False: a limit or a failed page stopped it)
    page_req = req.model_copy(update={"query": None, "max_pages": 1})
    synth = False
    kinds = {_shape(i) for i in items}
    while len(pages) < max_pages:
        nxt = find_next_page(page.raw or b"", base, seen)
        if nxt:
            nxt = keep_query(nxt, base)
            nxt = None if nxt in seen else nxt
        # count shown but pages linked only by script; or no pager in the HTML at all under a full page:
        # try the page's own page parameter (kept only while it brings new entries of the same kind)
        guess = (total and len(pages) < total) or (not total and (synth or len(pages) == 1) and len(items) >= 10)
        if not nxt and guess:
            nxt = page_url(url, len(pages) + 1, first.raw)
            nxt = None if nxt in seen else nxt
            synth = nxt is not None
        if not nxt:
            stop = "reached the last page" if total and len(pages) >= total else "no next page"
            complete = not (total and not floor and len(pages) < total)
            break
        seen.add(nxt)
        res = await router.fetch(page_req.model_copy(update={"url": nxt}))
        attempts += res.attempts
        final = str(res.meta.get("final_url") or nxt)
        got = _items(res)
        if res.status != JobStatus.DONE or not got or not res.raw:
            why = res.status.value if res.status != JobStatus.DONE else "with no entries"
            stop = f"page {len(pages) + 1} ended {why}"
            complete = False
            break
        if final in seen - {nxt} or urlsplit(final).path in ("", "/") or res.raw == page.raw:
            stop = f"page {len(pages) + 1} repeated an earlier page"
            complete = not (total and len(pages) < total)  # the site counts more pages than were read
            break
        new = [i for i in got if _key(i) not in keys]
        if not new:
            stop = f"page {len(pages) + 1} had no new items"
            complete = not (total and len(pages) < total)  # the site counts more pages than were read
            break
        same = [i for i in new if _shape(i) in kinds]
        if not same:
            stop = f"page {len(pages) + 1} lists something else (no more entries)"
            complete = not (total and len(pages) < total)  # the site counts more pages than were read
            break
        last = len(same) < len(new)  # the entries end on this page; the rest is other links
        new = same
        seen.add(final)
        pages.append(nxt)
        raw_count = len(new)
        if keep is not None:
            new = keep(new)
        keys |= {_key(i) for i in new}
        merged += new
        log.info("page %d: %d new items (%d kept)", len(pages), raw_count, len(new), extra={"url": nxt})
        page, base = res, final
        if last:
            stop = f"entries end on page {len(pages)}"
            break
    else:
        complete = bool(auto and total and not floor and len(pages) >= total)
        stop = "reached the last page" if complete else f"stopped at {max_pages} pages"
    note = f"{found}{len(pages)} page(s), {len(merged)} items; {stop}"
    return first.model_copy(
        update={
            "data": {**first.data, "items": merged},
            "attempts": attempts,
            "meta": {
                **first.meta,
                "pages": pages,
                "pages_complete": complete,
                "pagination": note,
                **({"total_pages": total} if total else {}),
            },
        }
    )
