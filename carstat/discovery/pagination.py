"""Follow a listing's next pages and merge their items into one result.

Universal evidence for "the next page", read from the page itself:
  1. <link rel="next"> / <a rel="next">
  2. a link whose text, aria-label, title or class says next (next, next page, arrows like &raquo;)
  3. inside a pagination block (class/id/role with pag/nav), the link numbered current page + 1
Only same-host links, never a page already seen. Every page goes through the normal router ladder, so
rate limits, warm browsers and block handling apply per page. Stops at max_pages, on a page that fails,
bounces to the front page, repeats a page, or adds no new items.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qsl, urljoin, urlsplit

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


def _items(res: FetchResult) -> list[Any] | None:
    data = res.data if isinstance(res.data, dict) else None
    items = data.get("items") if data else None
    return items if isinstance(items, list) else None


def _key(item: Any) -> str:
    return str(item.get("url") or item) if isinstance(item, dict) else str(item)


async def paginate(
    router: Router,
    req: FetchRequest,
    first: FetchResult,
    url: str,
    *,
    max_pages: int,
    keep: Callable[[list[Any]], list[Any]] | None = None,
) -> FetchResult:
    """Fetch up to max_pages-1 further pages after `first` and merge their items into it."""
    items = _items(first)
    if max_pages <= 1 or first.status != JobStatus.DONE or items is None or not first.raw:
        return first
    assert isinstance(first.data, dict)
    merged = list(items)
    keys = {_key(i) for i in merged}
    attempts = list(first.attempts)
    pages = [url]
    seen = {url, str(first.meta.get("final_url") or url)}
    page, base = first, str(first.meta.get("final_url") or url)
    stop = "no next page"
    page_req = req.model_copy(update={"query": None, "max_pages": 1})
    while len(pages) < max_pages:
        nxt = find_next_page(page.raw or b"", base, seen)
        if not nxt:
            stop = "no next page"
            break
        seen.add(nxt)
        res = await router.fetch(page_req.model_copy(update={"url": nxt}))
        attempts += res.attempts
        final = str(res.meta.get("final_url") or nxt)
        got = _items(res)
        if res.status != JobStatus.DONE or got is None or not res.raw:
            stop = f"page {len(pages) + 1} ended {res.status.value}"
            break
        if final in seen - {nxt} or urlsplit(final).path in ("", "/") or res.raw == page.raw:
            stop = f"page {len(pages) + 1} repeated an earlier page"
            break
        new = [i for i in got if _key(i) not in keys]
        if not new:
            stop = f"page {len(pages) + 1} had no new items"
            break
        seen.add(final)
        pages.append(nxt)
        raw_count = len(new)
        if keep is not None:
            new = keep(new)
        keys |= {_key(i) for i in new}
        merged += new
        log.info("page %d: %d new items (%d kept)", len(pages), raw_count, len(new), extra={"url": nxt})
        page, base = res, final
    else:
        stop = f"stopped at max_pages={max_pages}"
    note = f"{len(pages)} page(s), {len(merged)} items; {stop}"
    return first.model_copy(
        update={
            "data": {**first.data, "items": merged},
            "attempts": attempts,
            "meta": {**first.meta, "pages": pages, "pagination": note},
        }
    )
