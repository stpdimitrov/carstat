"""Utility pages of a site (account, posting an ad, help, a dealer's own page): never a listing of what a
search asks for. Generic web vocabulary, several languages."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import parse_qsl, unquote, urlsplit

_UTILITY = re.compile(
    r"^(?:my-[\w-]+|my(?:account|lots|ads|listings|profile|orders|searches|garage|page)|account|accounts|profile|profiles|user|users|member|members|login|log-in|signin|sign-in|logout"
    r"|register|signup|sign-up|auth|sso|cart|basket|checkout|wishlist|watchlist|saved\w*|favou?rites?"
    r"|sell|sell-\w+|post-ad|place-ad|new-ad|anzeigenaufgabe|inserieren|meine?-[\w-]+|konto"
    r"|company|companies|dealer|dealers|seller|sellers"
    r"|help|hilfe|support|faq|faqs|contact|kontakt|about|about-us|impressum|imprint|legal|terms|privacy"
    r"|datenschutz|agb|cookies?)$",
    re.I,
)


def is_utility(segs: list[str]) -> bool:
    """Any path segment names a utility page (/my-account, /sell, /company/acme, /savedsearch)."""
    return any(_UTILITY.match(unquote(s)) for s in segs)


_SEARCH_KEYS = {
    "q",
    "query",
    "keyword",
    "keywords",
    "kw",
    "k",
    "search",
    "searchtext",
    "search_text",
    "searchterm",
    "term",
    "text",
    "free",
    "freetext",
    "s",
}


def searched_for(url: str | None) -> str | None:
    """The free text an address searches for (?q=panda+4x4 -> "panda 4x4"), or None when it carries none."""
    if not url:
        return None
    for k, v in parse_qsl(urlsplit(url).query):
        flag = v.strip().lower() in ("true", "false", "on", "off", "yes", "no", "all", "any")
        if k.lower() in _SEARCH_KEYS and any(c.isalpha() for c in v) and len(v.strip()) >= 2 and not flag:
            return " ".join(v.lower().split())
    return None


def names_all(text: str, words: list[str]) -> bool:
    """Every word appears in the text, as typed or transliterated ("škoda" names "skoda")."""

    def fold(t: str) -> str:
        return "".join(c for c in unicodedata.normalize("NFKD", t.lower()) if not unicodedata.combining(c))

    have = fold(text)
    return all(fold(w) in have for w in words)
