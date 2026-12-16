"""Per-site mappings: the first step of the normalizer. A mapping turns one raw row from a known source
(api-anything site name or domain) into canonical field names. Keep them tiny; the alias tables in the
schemas already handle most sources.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

SiteMapping = Callable[[dict[str, Any]], dict[str, Any]]
_MAPPINGS: dict[str, tuple[str, SiteMapping]] = {}


def site_mapping(source: str, schema: str) -> Callable[[SiteMapping], SiteMapping]:
    def deco(fn: SiteMapping) -> SiteMapping:
        _MAPPINGS[source] = (schema, fn)
        return fn

    return deco


def get_mapping(source: str | None) -> tuple[str, SiteMapping] | None:
    if not source:
        return None
    return _MAPPINGS.get(source) or _MAPPINGS.get(source.removeprefix("www."))


@site_mapping("iaai", "vehicle")
def _iaai(row: dict[str, Any]) -> dict[str, Any]:
    # api-anything iaai.searchVehicles -> {title, url, details}; details is free text the schema parses.
    out = {"title": row.get("title"), "url": row.get("url"), "description": row.get("details")}
    # ACV = IAA's actual-cash-value estimate, not a price: keep it as an attribute (tracked in history).
    m = re.search(r"ACV:?\s*([$€£]?\s?[\d,.]+\s*(?:[A-Z]{3})?)", str(row.get("details") or ""))
    if m:
        out["acv"] = m.group(1).strip()
    return out
