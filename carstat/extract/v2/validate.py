"""The acceptance test every candidate list must pass, whatever produced it (structured data, recipe, Claude).

A clean entry has a name (not a price, date or a label most entries share, like "Forhandlerlogo"), and a link
of its own to a page on this site (not a data endpoint, an asset, a modal on a CDN or a help page). A list is
accepted when it has at least MIN_CLEAN clean entries and most of its entries are clean; unclean entries are
dropped from the accepted list (they are counted in the report). Candidates are ranked by clean entries,
cleanliness and how many carry a price.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlsplit

from carstat.discovery.utility import is_utility
from carstat.extract.items import INTERNAL_PATH, is_title
from carstat.extract.v2.structured import _same_site

MIN_CLEAN = 3
MIN_RATIO = 0.7
_ASSET = re.compile(r"\.(?:jpe?g|png|webp|gif|svg|avif|js|css|json|pdf)(?:$|\?)", re.I)
_MODAL = re.compile(r"(?:^|[/_-])(?:modal|popup|overlay|tooltip|info-modal)(?:[/_.-]|$)", re.I)


@dataclass
class Verdict:
    source: str
    items: list[dict[str, Any]]  # the clean entries
    total: int
    reasons: Counter[str] = field(default_factory=Counter)
    call: dict[str, Any] | None = None  # the page's data call the entries came from

    @property
    def clean(self) -> int:
        return len(self.items)

    @property
    def ratio(self) -> float:
        return self.clean / self.total if self.total else 0.0

    @property
    def ok(self) -> bool:
        return self.clean >= MIN_CLEAN and self.ratio >= MIN_RATIO

    @property
    def score(self) -> float:
        if not self.items:
            return 0.0
        fields = sum(bool(i.get("price")) for i in self.items) / len(self.items)
        bonus = 1.15 if not self.source.startswith(("html", "recipe")) else 1.0  # typed data beats layout
        return self.clean * self.ratio**2 * (1 + 0.5 * fields) * bonus

    def describe(self) -> str:
        why = ", ".join(f"{n} {r}" for r, n in self.reasons.most_common(3))
        return f"{self.source}: {self.clean}/{self.total} clean" + (f" ({why})" if why else "")


def _labels(items: list[dict[str, Any]]) -> set[str]:
    """A short title most entries share word for word, that their own links don't spell, is a label
    ("Sponsored", "Forhandlerlogo", "Excl. Govt. Charges"), not a name. "Fiat Panda" on many entries whose
    links read /fiat/panda/123 is a name."""
    counts = Counter(str(i.get("title") or "").strip().lower() for i in items)
    out = set()
    for t, n in counts.items():
        if not t or n < 3 or n * 4 < len(items) or len(t.split()) > 3:
            continue
        words = [w for w in re.findall(r"[^\W\d_]{3,}", t)]
        urls = [
            unquote(str(i.get("url") or "")).lower() for i in items if str(i.get("title") or "").strip().lower() == t
        ]
        if not any(w in u for w in words for u in urls):
            out.add(t)
    return out


def entry_problem(item: dict[str, Any], base_url: str, labels: set[str]) -> str | None:
    title = str(item.get("title") or "").strip()
    if not title or len(title) < 3 or not any(c.isalpha() for c in title) or not is_title(title):
        return "no name"
    if title.lower() in labels:
        return "label as name"
    url = str(item.get("url") or "")
    if not url:
        return "no link"
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not _same_site(parts.hostname, urlsplit(base_url).hostname):
        return "link off site"
    if INTERNAL_PATH.search(parts.path) or _ASSET.search(parts.path) or _MODAL.search(parts.path):
        return "link not a page"
    segs = [s for s in parts.path.split("/") if s]
    if not segs or is_utility(segs[:2]):
        return "link not an entry"
    return None


def judge(source: str, items: list[dict[str, Any]], base_url: str) -> Verdict:
    labels = _labels(items)
    v = Verdict(source=source, items=[], total=len(items))
    seen: Counter[str] = Counter(str(i.get("url") or "") for i in items)
    kept: set[str] = set()
    for i in items:
        why = entry_problem(i, base_url, labels)
        url = str(i.get("url") or "")
        if why is None and seen[url] * 3 > len(items) and seen[url] > 2:
            why = "shared link"
        if why is None and url in kept:
            continue  # the same entry twice (a "top" slot repeating a listing): keep one, not a fault
        if why:
            v.reasons[why] += 1
        else:
            kept.add(url)
            v.items.append(i)
    v.total -= sum(1 for i in items if str(i.get("url") or "") in kept) - len(kept)  # duplicates don't count
    return v


def best(verdicts: list[Verdict]) -> Verdict | None:
    ok = [v for v in verdicts if v.ok]
    return max(ok, key=lambda v: v.score) if ok else None
