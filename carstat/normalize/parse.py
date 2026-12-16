"""Small, pure value parsers shared by schemas."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

_CURRENCY_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY", "₹": "INR", "лв": "BGN", "zł": "PLN", "CHF": "CHF"}
_ISO = re.compile(r"\b(USD|EUR|GBP|JPY|CAD|AUD|CHF|BGN|PLN|RON|CZK|HUF|SEK|NOK|DKK|INR|CNY)\b", re.I)
_NUM = re.compile(r"-?\d[\d\s.,']*")


def parse_number(v: Any) -> Decimal | None:
    """'1,234.50' '1.234,50' '1 234' '86,067' -> Decimal."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float, Decimal)):
        return Decimal(str(v))
    m = _NUM.search(str(v))
    if not m:
        return None
    s = re.sub(r"[\s']", "", m.group(0)).rstrip(".,")
    if "," in s and "." in s:
        s = s.replace(",", "") if s.rfind(".") > s.rfind(",") else s.replace(".", "").replace(",", ".")
    elif "," in s:
        head, _, tail = s.rpartition(",")
        s = s.replace(",", "") if len(tail) == 3 else head.replace(",", "") + "." + tail
    elif s.count(".") > 1:
        s = s.replace(".", "")
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def parse_currency(v: Any) -> str | None:
    if v is None:
        return None
    s = str(v)
    m = _ISO.search(s)
    if m:
        return m.group(1).upper()
    for sym, code in _CURRENCY_SYMBOLS.items():
        if sym in s:
            return code
    return None


def parse_price(v: Any) -> tuple[Decimal | None, str | None]:
    if isinstance(v, dict):  # schema.org Offer / PriceSpecification
        return parse_number(v.get("price") or v.get("lowPrice")), parse_currency(v.get("priceCurrency"))
    return parse_number(v), parse_currency(v)


_DATE_FORMATS = ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%d.%m.%Y", "%d/%m/%Y", "%m/%d/%Y", "%b %d, %Y", "%d %b %Y")


def parse_date(v: Any) -> datetime | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=UTC)
    if isinstance(v, (int, float)):  # epoch s or ms
        ts = float(v) / (1000 if v > 1e11 else 1)
        return datetime.fromtimestamp(ts, UTC)
    s = str(v).strip()
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=UTC)
    except ValueError:
        pass
    for f in _DATE_FORMATS:
        try:
            return datetime.strptime(s, f).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def key_of(name: str) -> str:
    """Normalize a source field name for alias lookup: 'Sale Date' / 'sale_date' -> 'saledate'."""
    return re.sub(r"[^a-z0-9]", "", name.lower())
