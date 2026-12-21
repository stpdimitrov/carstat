"""Navigation by Claude: when no search template, link or form led to a listing, show the model the site's
links and forms and let it name the listing address (one call per site; the address that works is saved as
the site's search template by the caller)."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urljoin, urlsplit

from lxml import etree
from lxml import html as lxml_html

from carstat.extract.items import _text, decode_html
from carstat.extract.v2 import llm as llm_mod
from carstat.extract.v2.structured import _same_site

log = logging.getLogger(__name__)
MAX_LINKS = 400


def site_map(page_html: str | bytes, base_url: str) -> str:
    """The page's same-site links (text -> address) and forms (action, method, fields), one per line."""
    try:
        doc = lxml_html.fromstring(decode_html(page_html))
    except (ValueError, etree.ParserError):
        return ""
    host = urlsplit(base_url).hostname
    lines: list[str] = []
    seen: set[str] = set()
    for a in doc.iter("a"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        url = urljoin(base_url, href)
        if url in seen or not _same_site(urlsplit(url).hostname, host):
            continue
        seen.add(url)
        text = (_text(a) or a.get("title") or a.get("aria-label") or "")[:80]
        lines.append(f"link: {text} -> {url}")
        if len(lines) >= MAX_LINKS:
            break
    for form in doc.iter("form"):
        fields = []
        for el in form.iter("input", "select"):
            name = el.get("name")
            if not name or (el.get("type") or "").lower() in ("hidden", "submit", "button"):
                continue
            opts = [o.get("value") or _text(o) for o in el.iter("option")][:12] if el.tag == "select" else []
            fields.append(f"{name}" + (f"[{', '.join(o for o in opts if o)}]" if opts else ""))
        action = urljoin(base_url, form.get("action") or base_url)
        lines.append(f"form: {(form.get('method') or 'get').lower()} {action} fields: {'; '.join(fields)[:400]}")
    return "\n".join(lines)


async def listing_urls(
    page_html: str | bytes, base_url: str, words: str, profile: Any = None
) -> tuple[list[str], str | None, Any]:
    """(addresses best first, search template or None, note) from one model call; ([], None, why) when off."""
    site = (urlsplit(base_url).hostname or "").removeprefix("www.")
    client = llm_mod.get_llm(profile)
    if client is None:
        return [], None, f"model off ({llm_mod.off_reason(profile) or 'turned off'})"
    if not llm_mod.budget_left(site):
        return [], None, "model budget spent"
    links = site_map(page_html, base_url)
    if not links:
        return [], None, "no links"
    try:
        picked, i, o = await client.pick_listing(links, site, words)
    except Exception as e:
        return [], None, f"model {llm_mod.failed(e)}"
    llm_mod.record(site, i, o, client)
    host = urlsplit(base_url).hostname
    urls = []
    for u in picked.urls[:3]:
        url = urljoin(base_url, u.strip())
        if _same_site(urlsplit(url).hostname, host) and url not in urls:
            urls.append(url)
    tpl = picked.template if picked.template and "{query}" in picked.template else None
    if tpl:
        tpl = urljoin(base_url, tpl)
        if not _same_site(urlsplit(tpl.replace("{query}", "x")).hostname, host):
            tpl = None
    return urls, tpl, {"input_tokens": i, "output_tokens": o}
