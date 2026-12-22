"""The acceptance test every candidate list must pass, whatever produced it (structured data, recipe, Claude).

A clean entry has a name (not a price, date or a label most entries share, like "Forhandlerlogo"), and a link
of its own to a page on this site (not a data endpoint, an asset, a modal on a CDN or a help page). A list is
accepted when it has at least MIN_CLEAN clean entries and most of its entries are clean; unclean entries are
dropped from the accepted list (they are counted in the report). Candidates are ranked by clean entries,
cleanliness and how many carry a price.
"""

from __future__ import annotations

import itertools
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from carstat.discovery.utility import is_utility
from carstat.extract.items import INTERNAL_PATH, is_title
from carstat.extract.v2.structured import _same_site

_DIGITS = re.compile(r"\d{5,}")
_HEX = re.compile(r"(?=[0-9a-f-]*\d)[0-9a-f]{8,}(?:-[0-9a-f]{4,})*", re.I)
_TOKEN = re.compile(r"[A-Za-z0-9_-]{8,16}")


def has_entry_id(url: str) -> bool:
    """The address names one record: a long number (/7076548, -672553916.htm), a hex or UUID, or a random
    mixed-case token (/AeuhXSpdUyg/). Category, filter and facet pages (/corolla/hybrid-fueltype/,
    /l/auto-diversen/) name none."""
    parts = urlsplit(url)
    segs = [s for s in unquote(parts.path).split("/") if s] + [v for _k, v in parse_qsl(parts.query)]
    for seg in segs:
        seg = seg.rsplit(".", 1)[0] if "." in seg[-6:] else seg
        if _DIGITS.search(seg) or _HEX.search(seg):
            return True
        if _TOKEN.fullmatch(seg) and sum(c.isupper() for c in seg) >= 2 and sum(c.islower() for c in seg) >= 2:
            flips = sum(1 for a, b in itertools.pairwise(seg) if a.islower() and b.isupper())
            if flips >= 2 or any(c.isdigit() for c in seg):
                return True
    return False


def id_share(items: list[dict[str, Any]]) -> float:
    urls = [str(i.get("url") or "") for i in items if isinstance(i, dict) and i.get("url")]
    return sum(has_entry_id(u) for u in urls) / len(urls) if urls else 0.0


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
    ids_required: bool = False  # the page links records by id: a list of id-less links is navigation

    @property
    def ids(self) -> float:
        return id_share(self.items)

    @property
    def clean(self) -> int:
        return len(self.items)

    @property
    def ratio(self) -> float:
        return self.clean / self.total if self.total else 0.0

    @property
    def ok(self) -> bool:
        return self.clean >= MIN_CLEAN and self.ratio >= MIN_RATIO and (not self.ids_required or self.ids >= 0.5)

    @property
    def score(self) -> float:
        if not self.items:
            return 0.0
        fields = sum(bool(i.get("price")) for i in self.items) / len(self.items)
        bonus = 1.15 if not self.source.startswith(("html", "recipe")) else 1.0  # typed data beats layout
        return self.clean * self.ratio**2 * (1 + 0.5 * fields) * bonus * (0.25 + 0.75 * self.ids)

    def describe(self) -> str:
        why = ", ".join(f"{n} {r}" for r, n in self.reasons.most_common(3))
        ids = f", {self.ids:.0%} with ids" if self.items else ""
        return f"{self.source}: {self.clean}/{self.total} clean{ids}" + (f" ({why})" if why else "")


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


_REDIRECT_SEG = {"url", "redirect", "redir", "click", "clk", "out", "go", "track", "aclk"}
_REDIRECT_KEYS = {"url", "u", "dest", "destination", "target", "redirect", "to"}


def _redirect(parts: Any, page_host: str | None) -> bool:
    """An ad or tracking hop (ads.site.com/x/url/<token>, /out?url=...) rather than the entry's own page."""
    host = (parts.hostname or "").removeprefix("www.")
    other_host = host != (page_host or "").removeprefix("www.")
    segs = {s.lower() for s in parts.path.split("/") if s}
    keys = {k.lower() for k, _ in parse_qsl(parts.query)}
    return (other_host and bool(segs & _REDIRECT_SEG)) or bool(keys & _REDIRECT_KEYS and segs & _REDIRECT_SEG)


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
    if _redirect(parts, urlsplit(base_url).hostname):
        return "redirect link"
    segs = [s for s in parts.path.split("/") if s]
    if not segs or is_utility(segs[:2]):
        return "link not an entry"
    return None


def _words(text: str) -> set[str]:
    plain = unicodedata.normalize("NFKD", text.lower()).encode("ascii", "ignore").decode()
    return {w for w in re.findall(r"[a-z0-9]+", plain) if len(w) >= 3 and not w.isdigit()}


def strip_shared_prefix(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Button text glued before most titles ("Save to favourites Fiat Panda ..."): taken off."""
    titles = [str(i.get("title") or "").split() for i in items]
    if len(items) < 4:
        return items
    for n in range(4, 1, -1):
        heads = Counter(" ".join(t[:n]) for t in titles if len(t) > n)
        if not heads:
            continue
        head, count = heads.most_common(1)[0]
        cut = len(head) + 1
        hit = [i for i in items if str(i.get("title") or "").startswith(head + " ")]
        # button text: its words are in no link, and what follows it is the name the links spell
        in_links = sum(bool(_words(head) & _words(str(i.get("url") or ""))) for i in hit)
        rest_spelled = sum(bool(_words(str(i["title"])[cut:]) & _words(str(i.get("url") or ""))) for i in hit)
        if count * 2 >= len(items) and in_links * 5 <= len(hit) and rest_spelled * 2 >= len(hit):
            return [
                {**i, "title": str(i["title"])[cut:].strip()} if str(i.get("title") or "").startswith(head + " ") else i
                for i in items
            ]
    return items


def _off_link(items: list[dict[str, Any]]) -> set[int]:
    """Entries whose name shares no word with their own link, where nearly all others' names do: the
    name is some other text of the card ("On request", a badge)."""
    pairs = [
        (n, _words(str(i.get("title") or "")), _words(urlsplit(str(i.get("url") or "")).path))
        for n, i in enumerate(items)
    ]
    pairs = [(n, t, u) for n, t, u in pairs if u]
    if len(pairs) < 5:
        return set()
    spelled = {n for n, t, u in pairs if t & u}
    if len(spelled) < 0.8 * len(pairs):
        return set()
    return {n for n, _, _ in pairs if n not in spelled}


def judge(source: str, items: list[dict[str, Any]], base_url: str) -> Verdict:
    items = strip_shared_prefix(items)
    labels = _labels(items)
    off = _off_link(items)
    v = Verdict(source=source, items=[], total=len(items))
    seen: Counter[str] = Counter(str(i.get("url") or "") for i in items)
    kept: set[str] = set()
    for n, i in enumerate(items):
        why = entry_problem(i, base_url, labels) or ("name not in its link" if n in off else None)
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
