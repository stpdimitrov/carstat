"""Per-site mapping registry: the first step of the normalizer. A mapping turns one raw row from a known
source (api-anything site name or domain) into canonical field names. Mappings live in plugin modules
next to their schema in normalize/schemas/, never here. Keep them tiny; alias tables handle most sources.
"""

from __future__ import annotations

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
    from carstat.normalize.registry import _load

    _load()  # plugins register their mappings on import: load them before the first lookup
    return _MAPPINGS.get(source) or _MAPPINGS.get(source.removeprefix("www."))
