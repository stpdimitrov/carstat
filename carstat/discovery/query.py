"""A person's search text -> words to look for + structured filters, and filtering listed items by them.

'blue lamp from 2020 to 2024'        -> words [blue, lamp], year 2020..2024
'acme 550 2019-2021 under 30000'     -> words [acme, 550], year 2019..2021, price ..30000
'desk lamp since 2018 price 20-50'   -> words [desk, lamp], year 2018.., price 20..50
Numbers that are part of a name (model codes like 550) stay words; only numbers next to a range
phrase (from/to/between/since/after/before/under/over, 'X-Y', 'от/до') become filters.
Years are 4-digit numbers 1900..2100; any other range is read as a price range.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field

_N = r"(\d[\d\s.,]*\d|\d)"
_FROM = r"(?:from|since|after|starting|from year|от|след)"
_TO = r"(?:to|until|till|through|before|до|преди)"
_RANGE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(rf"\b(?:between)\s+{_N}\s+(?:and)\s+{_N}", re.I), "both"),
    (re.compile(rf"(?<!\w){_FROM}\s+{_N}\s+{_TO}\s+{_N}", re.I), "both"),
    (re.compile(r"(?<![\w-])(\d{4})\s*(?:-|\u2013|\.\.|to)\s*(\d{4})(?![\w-])", re.I), "both"),
    (re.compile(rf"\bprice\s+{_N}\s*(?:-|\u2013|\.\.)\s*{_N}", re.I), "both"),
    (re.compile(rf"(?<!\w){_FROM}\s+{_N}", re.I), "min"),
    (re.compile(rf"(?<!\w){_TO}\s+{_N}", re.I), "max"),
    (re.compile(rf"\b(?:under|below|max|up to|less than|cheaper than)\s+{_N}", re.I), "max"),
    (re.compile(rf"\b(?:over|above|min|at least|more than)\s+{_N}", re.I), "min"),
    (re.compile(r"(?<![\w-])(\d{4})\s*\+", re.I), "min"),
]
_STOP = {"and", "or", "the", "a", "an", "for", "with", "in", "of", "year", "years", "price"}
_STOP |= {"\u0433", "\u0433\u043e\u0434"}  # Bulgarian/Russian "y." / "year"
_TOKEN = re.compile(r"[^\W_]+", re.U)
# a 4-digit 1900..2100 that isn't part of a bigger number ("2 024 900", "12024", "2024.50", "2010 900 €")
_YEAR = re.compile(r"(?<!\d)(?<!\d\s)(?<!\d[.,])(19\d{2}|20\d{2}|2100)(?!\d)(?![.,]\d)(?!\s?\d{3}\b)")
_NUM = re.compile(r"\d[\d\s.,]*\d|\d")


class Filters(BaseModel):
    """Structured filters for listed items. Every field is optional; words must all appear in an item."""

    words: list[str] = Field(default_factory=list)
    text: str = Field(default="", exclude=True)  # the words as typed (case kept), for search boxes and APIs
    year_min: int | None = None
    year_max: int | None = None
    price_min: float | None = None
    price_max: float | None = None

    @property
    def has_ranges(self) -> bool:
        return any(v is not None for v in (self.year_min, self.year_max, self.price_min, self.price_max))

    def describe(self) -> str:
        parts = [" ".join(self.words)] if self.words else []
        if self.year_min is not None or self.year_max is not None:
            parts.append(f"year {self.year_min or ''}..{self.year_max or ''}")
        if self.price_min is not None or self.price_max is not None:
            parts.append(f"price {_fmt(self.price_min)}..{_fmt(self.price_max)}")
        return ", ".join(parts)


def _fmt(v: float | None) -> str:
    return "" if v is None else (str(int(v)) if v == int(v) else str(v))


def _number(s: str) -> float | None:
    s = re.sub(r"\s", "", s)
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", s):  # 30.000 / 30,000
        s = re.sub(r"[.,]", "", s)
    s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _is_year(v: float | None) -> bool:
    return v is not None and v == int(v) and 1900 <= v <= 2100


def parse(text: str) -> Filters:
    """Split search text into words and range filters (see module doc)."""
    f = Filters()
    rest = text
    for rx, kind in _RANGE_PATTERNS:
        for m in list(rx.finditer(rest)):
            nums = [_number(g) for g in m.groups()]
            if any(n is None for n in nums):
                continue
            lo, hi = (nums[0], nums[1]) if kind == "both" else ((nums[0], None) if kind == "min" else (None, nums[0]))
            if lo is not None and hi is not None and lo > hi:
                lo, hi = hi, lo
            years = all(_is_year(n) for n in (lo, hi) if n is not None)
            if years:
                f.year_min = int(lo) if lo is not None else f.year_min
                f.year_max = int(hi) if hi is not None else f.year_max
            else:
                f.price_min = lo if lo is not None else f.price_min
                f.price_max = hi if hi is not None else f.price_max
            rest = rest.replace(m.group(0), " ", 1)
    f.text = " ".join(t for t in _TOKEN.findall(rest) if t.lower() not in _STOP)
    f.words = [w for w in (t.lower() for t in _TOKEN.findall(rest)) if w not in _STOP and (len(w) >= 2 or w.isdigit())]
    return f


def merge(parsed: Filters, given: Filters | None) -> Filters:
    """Explicit filters from the request win field by field over what was parsed from the text."""
    if given is None:
        return parsed
    data = parsed.model_dump() | ({} if given.words else {"text": parsed.text})
    for k, v in given.model_dump(exclude_defaults=True).items():
        data[k] = [w.lower() for w in v] if k == "words" else v
    return Filters(**data)


# ---- matching listed items -------------------------------------------------------------------------


def _item_year(item: dict[str, Any]) -> int | None:
    """The item's year: from its title or label:value fields first, else the first year in its text."""
    named = [str(v) for k, v in item.items() if k not in ("url", "image", "text", "description", "price")]
    for s in [*named, str(item.get("text") or "")]:
        if m := _YEAR.search(s):
            return int(m.group(1))
    return None


def _item_price(item: dict[str, Any]) -> float | None:
    p = item.get("price")
    if not p:
        return None
    m = _NUM.search(str(p))
    return _number(m.group(0)) if m else None


def item_matches(item: Any, f: Filters, words: bool = True) -> bool:
    if not isinstance(item, dict):
        return not f.has_ranges and (not words or all(w in str(item).lower() for w in f.words))
    if words and not all(w in str(item).lower() for w in f.words):
        return False
    if f.year_min is not None or f.year_max is not None:
        y = _item_year(item)
        if y is None or (f.year_min is not None and y < f.year_min) or (f.year_max is not None and y > f.year_max):
            return False
    if f.price_min is not None or f.price_max is not None:
        p = _item_price(item)
        if p is None or (f.price_min is not None and p < f.price_min) or (f.price_max is not None and p > f.price_max):
            return False
    return True
