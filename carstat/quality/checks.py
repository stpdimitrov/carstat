"""The validation gate: a listing result is checked before anything from it is stored.

1. match   every item must match the query (words, year range, price range). Items that don't are dropped;
           when too few match (`CARSTAT_MIN_MATCH_RATE`), the page is the wrong page and the run is held.
2. count   the number of items scraped must agree with the result count the site shows ("1 234 results",
           "Намерени 57 обяви"), within `CARSTAT_COUNT_TOLERANCE`, when every page was read.
A run that fails a check ends `needs_review`: nothing is stored, the site's learned route is not saved,
and a person approves or rejects it (POST /v1/jobs/{id}/approve | reject).
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlsplit

from lxml import etree
from lxml import html as lxml_html

from carstat.core.models import FetchResult, JobStatus
from carstat.discovery.query import Filters, item_matches
from carstat.discovery.utility import names_all, searched_for
from carstat.extract.items import INTERNAL_PATH, decode_html, is_title

CHECKS = ("match", "count")

_NOUNS = (
    r"results?|listings?|ads|adverts|offers|matches|products|"
    r"обяви|обява|резултата|резултат|оферти|оферта|"
    r"treffer|angebote|ergebnisse|annonces|résultats|resultados|risultati|annunci|"
    r"ogłoszeń|ogłoszenia|wyników|inzeráty|výsledků"
)
_LEAD = r"(?:found|total|results?|намерени|общо|резултати|gefunden|trouvé|encontrados|trovati|znaleziono)"
_NUM = r"(\d{1,3}(?:[\s\u00a0.,']\d{3})+|\d+)"
_COUNT = [
    re.compile(rf"{_NUM}\s*(?:{_NOUNS})(?![^\W\d_])", re.I | re.U),
    re.compile(rf"{_LEAD}(?:\s+(?:\u0441\u0430|are|sind|sont))?\s*:?\s*{_NUM}(?!\d)", re.I | re.U),
]
_TOKEN = re.compile(r"[^\W_]+", re.U)


@dataclass
class Report:
    ok: bool = True
    reasons: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    shown_total: int | None = None
    scraped: int = 0
    matched: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reasons": self.reasons,
            "notes": self.notes,
            "shown_total": self.shown_total,
            "scraped": self.scraped,
            "matched": self.matched,
        }


def _int(s: str) -> int | None:
    digits = re.sub(r"\D", "", s)
    return int(digits) if digits and len(digits) < 9 else None


def page_text(raw: bytes | str) -> str:
    try:
        doc = lxml_html.fromstring(decode_html(raw))
    except (ValueError, etree.ParserError):
        return ""
    for bad in doc.xpath("//script|//style|//noscript|//template"):
        bad.drop_tree()
    return " ".join(" ".join(doc.itertext()).split())  # text nodes apart: "6 results" + "Acme" isn't "resultsAcme"


def shown_total(raw: bytes | str | None) -> int | None:
    """The result count the page shows for the search, or None when it shows none."""
    if not raw:
        return None
    found = shown_totals(raw)
    return found[0] if found else None


def shown_totals(raw: bytes | str | None) -> list[int]:
    """Every result count the page shows, in reading order (a page can show several: a side widget's
    "3 matches" before the listing's "182 results")."""
    if not raw:
        return []
    text = page_text(raw)[:200_000]
    out: list[int] = []
    for rx in _COUNT:
        for m in rx.finditer(text):
            n = _int(m.group(1))
            if n is not None and not (1900 <= n <= 2100 and m.group(1) == str(n)):  # "2024 cars" is a year
                out.append(n)
    return out


def _name_of(i: Any) -> str:
    """An entry's own name: its title and its link (whole text when it has neither)."""
    if isinstance(i, dict) and (i.get("title") or i.get("url")):
        return f"{i.get('title') or ''} {unquote(str(i.get('url') or ''))}".lower()
    return str(i).lower()


def _good_title(i: Any) -> bool:
    """A page entry (it keeps its card's text) needs a name; data rows name themselves in their own keys."""
    if not isinstance(i, dict) or ("text" not in i and "title" not in i):
        return True
    t = str(i.get("title") or "")
    return is_title(t) and any(c.isalpha() for c in t)


def _items(res: FetchResult) -> list[Any] | None:
    data = res.data if isinstance(res.data, dict) else None
    items = data.get("items") if data else None
    return items if isinstance(items, list) else None


def _path_words(url: str | None) -> set[str]:
    """Words in a URL's path: a browsed category page (/acme/540/) already stands for them."""
    if not url:
        return set()
    return {t.lower() for t in _TOKEN.findall(unquote(urlsplit(url).path))}


def _other_sections(items: list[Any]) -> tuple[set[int], str] | None:
    """Entries filed under another section than nearly all the rest (/v/cars/... vs /v/car-parts/...): a
    search across the whole site mixes in parts and accessories. Only when one section holds 75%+."""
    secs: dict[int, tuple[str, str]] = {}
    for n, i in enumerate(items):
        parts = [p for p in urlsplit(str(i.get("url") or "") if isinstance(i, dict) else "").path.split("/") if p]
        if len(parts) >= 3:
            secs[n] = (parts[0], parts[1])
    if len(secs) < 8:
        return None
    (top, count), *_ = Counter(secs.values()).most_common(1)
    if count < 0.75 * len(secs) or count == len(secs):
        return None
    out = {n for n, sec in secs.items() if sec[0] == top[0] and sec != top}
    return (out, ", ".join(sorted({"/".join(secs[n]) for n in out}))) if out else None


def check(
    res: FetchResult,
    f: Filters | None,
    *,
    min_match_rate: float,
    count_tolerance: float,
    skip: set[str] | frozenset[str] = frozenset(),
) -> tuple[FetchResult, Report]:
    """Run the checks on a finished result. Passing: misfit items dropped. Failing: status NEEDS_REVIEW."""
    rep = Report()
    items = _items(res)
    if res.status != JobStatus.DONE or items is None:
        return res, rep
    assert isinstance(res.data, dict)
    scraped = res.meta.get("items_scraped")
    rep.scraped = scraped if isinstance(scraped, int) else len(items)
    keep = items

    # 1. every item matches the query
    if f is not None and (f.words or f.has_ranges) and "match" not in skip:
        on_path = _path_words(res.meta.get("browsed_url"))  # only a browsed category page, never a search URL
        from carstat.discovery.site_search import translit  # paths are built from transliterated words

        left = [w for w in f.words if w not in on_path and translit(w).lower() not in on_path]
        if str(res.meta.get("route_key") or "").startswith("api:"):
            # an API op's answer to its own search for the words: its rows need not repeat them ("lots")
            left = []
        ranges = Filters(**{**f.model_dump(), "words": []})

        def has(text: str, w: str) -> bool:  # a word as typed, transliterated (бмв -> bmv) or unaccented
            return w in text or translit(w) in text or names_all(text, [w])

        # an entry names what it is in its title and link; its other text (a "similar ads" strip, the
        # site's menu, a seller's other cars) can name anything. A word no entry's name uses at all (a make
        # the site abbreviates: "VW") is not asked of the names.
        named = [w for w in left if any(has(_name_of(i), w) for i in items)] or left

        # A word few entries mention (under a quarter), while most entries name all the others, is the
        # site's own spelling of it (bilbasen lists "VW Golf" for "Volkswagen Golf", a dealer's text may
        # still say Volkswagen): judged on the other words. At most half the words are let off, so a page
        # about something else still fails.
        def share(ws: list[str]) -> float:
            return sum(all(has(str(i).lower(), w) for w in ws) for i in items) / len(items)

        rare = [w for w in left if share([w]) < 0.25]
        rest = [w for w in left if w not in rare]
        if rare and rest and len(rare) * 2 <= len(left) and share(rest) >= min_match_rate:
            left = rest
            named = [w for w in named if w not in rare] or left
            rep.notes.append(f"few entries name {' '.join(rare)} (the site's own spelling): judged on the rest")

        def fits(i: Any) -> bool:
            name, text = _name_of(i), str(i).lower()
            return all(has(name, w) for w in named) and all(has(text, w) for w in left) and item_matches(i, ranges)

        keep = [i for i in items if fits(i)]
        if other := _other_sections(keep):
            keep = [i for n, i in enumerate(keep) if n not in other[0]]
            rep.notes.append(f"dropped {len(other[0])} entries from other sections of the site ({other[1]})")
        rep.matched = len(keep)
        rate = len(keep) / len(items) if items else 1.0
        if items and rate < min_match_rate:
            rep.ok = False
            rep.reasons.append(
                f"only {len(keep)} of {len(items)} items match {f.describe()} "
                f"({rate:.0%} < {min_match_rate:.0%}): probably the wrong page"
            )
        elif len(keep) < len(items):
            rep.notes.append(f"dropped {len(items) - len(keep)} items that don't match {f.describe()}")

    # 1b. the entries are named and lead to pages, and the site searched for the words asked
    if f is not None and f.words and "match" not in skip:
        asked = searched_for(str(res.meta.get("browsed_url") or res.meta.get("final_url") or ""))
        if asked is not None and not names_all(asked, list(f.words)):
            rep.ok = False
            rep.reasons.append(f"the site searched for '{asked}', not '{' '.join(f.words)}'")
    if items and "match" not in skip and not str(res.meta.get("route_key") or "").startswith("api:"):
        unnamed = sum(not _good_title(i) for i in items)
        if unnamed * 2 > len(items):
            rep.ok = False
            rep.reasons.append(f"{unnamed} of {len(items)} entries have no name (a price or label as title)")
        internal = sum(
            bool(INTERNAL_PATH.search(urlsplit(str(i.get("url") or "")).path)) for i in items if isinstance(i, dict)
        )
        if internal * 2 > len(items):
            rep.ok = False
            rep.reasons.append(f"{internal} of {len(items)} entry links are data endpoints, not pages")

    # 2. scraped count vs the count the site shows
    if "count" not in skip:
        done_all = res.meta.get("pages_complete")
        complete = bool(done_all) if done_all is not None else int(res.meta.get("total_pages") or 1) <= 1
        pages = max(1, len(res.meta.get("pages") or [1]))
        per_page = -(-len(keep if keep is not None else items) // pages)
        counts = shown_totals(res.raw)
        # a count below the matching entries one page shows belongs to something else on the page
        plausible = [n for n in counts if n >= per_page]
        rep.shown_total = plausible[0] if plausible else (0 if 0 in counts else None)
        total = rep.shown_total
        if total is not None:
            if total == 0 and items:
                rep.ok = False
                rep.reasons.append(f"the site says 0 results but {len(items)} items were scraped (suggestions?)")
            elif complete:
                low = total * (1 - count_tolerance) - 2
                high = total * (1 + count_tolerance) + 3 * pages + 2
                if rep.scraped < low or rep.scraped > high:
                    rep.ok = False
                    rep.reasons.append(
                        f"the site shows {total} results but {rep.scraped} were scraped "
                        f"(allowed {max(0, int(low))}..{int(high)})"
                    )
                else:
                    rep.notes.append(f"count ok: site shows {total}, scraped {rep.scraped}")

    if not rep.ok:
        meta = {**res.meta, "review": rep.as_dict()}
        return res.model_copy(update={"status": JobStatus.NEEDS_REVIEW, "meta": meta}), rep
    meta = {**res.meta, "checks": rep.as_dict()}
    if keep is items:
        return res.model_copy(update={"meta": meta}), rep
    if not keep:
        return res.model_copy(update={"status": JobStatus.NO_DATA, "data": None, "meta": meta}), rep
    return res.model_copy(update={"data": {**res.data, "items": keep}, "meta": meta}), rep


def hold(res: FetchResult, reason: str) -> FetchResult:
    """Hold a result for a person (new route): status NEEDS_REVIEW with the reason added."""
    review = dict(res.meta.get("review") or res.meta.get("checks") or Report().as_dict())
    review["ok"] = False
    review["reasons"] = [*review.get("reasons", []), reason]
    return res.model_copy(update={"status": JobStatus.NEEDS_REVIEW, "meta": {**res.meta, "review": review}})
