"""Utility pages of a site (account, posting an ad, help, a dealer's own page): never a listing of what a
search asks for. Generic web vocabulary, several languages."""

from __future__ import annotations

import re
from urllib.parse import unquote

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
