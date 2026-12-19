"""Classify a fetched page: blocked / JS shell / empty / ok. Pure function, no I/O."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum


class Verdict(StrEnum):
    OK = "ok"
    BLOCKED = "blocked"
    NEEDS_JS = "needs_js"
    EMPTY = "empty"


@dataclass(frozen=True)
class Detection:
    verdict: Verdict
    reason: str


BLOCK_STATUSES = {
    401: "401 unauthorized",
    403: "403 forbidden",
    406: "406 not acceptable (request filter)",
    429: "429 rate limited",
}

# Strong markers: a page carrying these IS a challenge/block page.
_CHALLENGE_MARKERS: list[tuple[str, str]] = [
    (r"<title>\s*just a moment\.\.\.", "cloudflare interstitial"),
    (r"cf-browser-verification|cf_chl_opt|window\._cf_chl", "cloudflare challenge"),
    (r"attention required!\s*\|\s*cloudflare", "cloudflare block page"),
    (r"checking (?:if the site connection is secure|your browser before accessing)", "browser check"),
    (r"<title>\s*access denied\s*</title>|you don't have permission to access", "access denied page"),
    (r"incapsula incident id|request unsuccessful\. incapsula", "imperva/incapsula"),
    (r"px-captcha|human verification challenge", "perimeterx"),
    (r"geo\.captcha-delivery\.com|ct\.captcha-delivery\.com", "datadome"),
    (r"verify you are (?:a )?human|unusual traffic from your computer", "human check"),
    (r"ups,? bist du ein mensch|bist du ein mensch\s*\?|zugriff verweigert", "human check"),
    (r"errors\.edgesuite\.net|access denied.{0,200}reference\s*#", "akamai block"),
]
# Weak markers: legit pages include these too (login captchas, vendor scripts, a page that merely
# NAMES a vendor). They count only on thin pages, and are matched as markup/resource URLs, never as
# plain words. `in_browser`: whether they still count on a browser-rendered page. Vendor scripts stay
# on pages after a solved challenge, so only real widgets/prompts count there; genuine block pages in
# a browser are caught by the strong markers above.
_WEAK_MARKERS: list[tuple[str, str, bool]] = [
    # Cloudflare injects challenge-platform JS (bot detection) into normal pages as well.
    (r"/cdn-cgi/challenge-platform", "cloudflare challenge script", False),
    (r'class=["\'][^"\']*cf-turnstile|challenges\.cloudflare\.com/turnstile', "cloudflare turnstile", False),
    (r'class=["\'][^"\']*(?:g-recaptcha|h-captcha)|recaptcha/api\.js|hcaptcha\.com/1/api\.js', "captcha", True),
    (r"are you a (?:human|robot)\s*\?", "human check", True),
    (r"_incapsula_resource", "imperva/incapsula", False),
    (
        r"client\.perimeterx\.net|px-cdn\.net|px-cloud\.net|js\.datadome\.co|\.datado\.me/",
        "bot-management script",
        False,
    ),
]
_CHALLENGE_RE = [(re.compile(p, re.I), r) for p, r in _CHALLENGE_MARKERS]
_WEAK_RE = [(re.compile(p, re.I), r, b) for p, r, b in _WEAK_MARKERS]
WEAK_THIN_CHARS = 1_500
RENDERED_TRUST_CHARS = 500  # rendered DOM with this much text and no challenge markers beats stale headers

_JS_SHELL_MARKERS = re.compile(
    r"(?:you need to enable javascript|please enable javascript|javascript is (?:required|disabled)"
    r"|<noscript>[^<]{0,200}javascript)",
    re.I,
)
_SPA_ROOT = re.compile(r'<div[^>]+id=["\'](?:root|app|__next|__nuxt|svelte)["\'][^>]*>\s*</div>', re.I)
_TAGS = re.compile(r"<script\b.*?</script>|<style\b.*?</style>|<[^>]+>", re.I | re.S)
_WS = re.compile(r"\s+")
_LINK = re.compile(r"<a\s[^>]*href=", re.I)
BLOCK_PAGE_MAX_LINKS = 10  # a site's real page links to dozens of places; a wall page to a handful

MIN_TEXT_CHARS = 200
NOT_FOUND_REASON = "not found (404/410): check the URL"
_SCAN_LIMIT = 200_000


def visible_text_len(html: str) -> int:
    return len(_WS.sub(" ", _TAGS.sub(" ", html)).strip())


def detect(
    status: int | None,
    body: bytes | str | None,
    headers: Mapping[str, str] | None = None,
    *,
    rendered: bool = False,
    expected_hits: int | None = None,
) -> Detection:
    """Classify a response.

    rendered: body came from a real browser (so a thin page is EMPTY, not NEEDS_JS).
    expected_hits: number of user-selector matches; 0 means the selectors found nothing.
    """
    h = {k.lower(): v for k, v in (headers or {}).items()}
    html = (body.decode("utf-8", "replace") if isinstance(body, bytes) else (body or ""))[:_SCAN_LIMIT]

    for rx, reason in _CHALLENGE_RE:
        if rx.search(html):
            return Detection(Verdict.BLOCKED, reason)
    text_len = visible_text_len(html)
    # A browser's status/headers can belong to an earlier hop (e.g. the 403 challenge before a solved
    # redirect), while its DOM is what the page shows now. So for rendered pages a rich DOM with no
    # challenge markers wins over stale status/headers.
    rich_rendered = rendered and text_len >= RENDERED_TRUST_CHARS
    stale_cf = h.get("cf-mitigated") == "challenge"  # Cloudflare's challenge hop: its 403 can outlive the solve
    if rich_rendered and status in BLOCK_STATUSES and not stale_cf and len(_LINK.findall(html)) < BLOCK_PAGE_MAX_LINKS:
        # a wordy wall page (Akamai/DataDome: "why was I blocked", a support id) answering 401/403/429 with
        # almost no links is the wall itself, not a solved page
        rich_rendered = False
    # cf-mitigated rides on the challenge response. In a browser, once the challenge is solved the page's
    # own status follows while the header can stay from the earlier hop. A challenge never answers
    # 404/410, so a rendered 404/410 with no challenge markers (checked above) means: solved, page missing.
    solved_in_browser = rendered and status in (404, 410)
    if h.get("cf-mitigated") == "challenge" and not rich_rendered and not solved_in_browser:
        return Detection(Verdict.BLOCKED, "cloudflare cf-mitigated header")
    if status in BLOCK_STATUSES and not rich_rendered:
        return Detection(Verdict.BLOCKED, BLOCK_STATUSES[status])
    if status == 503 and ("cloudflare" in h.get("server", "").lower() or text_len < WEAK_THIN_CHARS):
        return Detection(Verdict.BLOCKED, "503 from edge")
    if status is not None and status >= 400 and not (rich_rendered and status in BLOCK_STATUSES):
        # 404/410/5xx are real errors, not bot walls: don't escalate to stealth for them.
        return Detection(Verdict.EMPTY, NOT_FOUND_REASON if status in (404, 410) else f"http {status}")
    if text_len < WEAK_THIN_CHARS:
        for rx, reason, in_browser in _WEAK_RE:
            if (in_browser or not rendered) and rx.search(html):
                return Detection(Verdict.BLOCKED, reason)

    if not rendered and (_JS_SHELL_MARKERS.search(html) or _SPA_ROOT.search(html)) and text_len < 2_000:
        return Detection(Verdict.NEEDS_JS, "javascript shell")
    if text_len < MIN_TEXT_CHARS:
        return Detection(Verdict.EMPTY if rendered else Verdict.NEEDS_JS, f"thin page ({text_len} chars of text)")
    if expected_hits == 0:
        return Detection(Verdict.EMPTY if rendered else Verdict.NEEDS_JS, "selectors matched nothing")
    return Detection(Verdict.OK, "ok")
