"""Schema registry. A schema = pydantic model + field aliases + dedupe key + optional enrich step.

Core stays domain-agnostic: domain knowledge lives only in the schema modules registered here.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from decimal import Decimal
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field, field_validator

from carstat.normalize.parse import parse_date, parse_number

_REGISTRY: dict[str, type[BaseRecord]] = {}


def url_hash(url: str) -> str:
    u = url.strip().split("#", 1)[0].rstrip("/").lower()
    return hashlib.sha256(u.encode()).hexdigest()[:32]


class BaseRecord(BaseModel):
    """Fields every schema has. Unknown source fields go to `attributes`."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: ClassVar[str] = "base"
    # canonical field -> source keys (already passed through parse.key_of)
    aliases: ClassVar[dict[str, tuple[str, ...]]] = {
        "title": ("title", "name", "headline", "label"),
        "url": ("url", "link", "href", "detailurl", "permalink", "canonical"),
        "price": ("price", "amount", "cost", "currentbid", "currentprice", "saleprice", "offers"),
        "currency": ("currency", "pricecurrency"),
        "date": ("date", "datetime", "posted", "posteddate", "published", "enddate"),
        "description": ("description", "details", "summary", "text"),
        "image": ("image", "img", "imageurl", "thumbnail", "photo"),
    }
    # JSON-LD @type values that indicate this schema
    jsonld_types: ClassVar[tuple[str, ...]] = ()
    # Source field names (key_of-normalized) that are distinctive for this schema, for auto-detection
    detect_keys: ClassVar[tuple[str, ...]] = ()
    # rows with no telling keys (title/url/free text): a pattern most rows' text shows picks the schema
    detect_text: ClassVar[re.Pattern[str] | None] = None

    title: str | None = None
    url: str | None = None
    price: Decimal | None = None
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    date: datetime | None = None
    description: str | None = None
    image: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)

    @field_validator("price", mode="before")
    @classmethod
    def _price(cls, v: Any) -> Any:
        return parse_number(v) if isinstance(v, str) else v

    @field_validator("date", mode="before")
    @classmethod
    def _date(cls, v: Any) -> Any:
        return parse_date(v) if isinstance(v, (str, int, float)) else v

    @classmethod
    def enrich(cls, data: dict[str, Any]) -> dict[str, Any]:
        """Derive missing fields from text (schema-specific). Must not overwrite existing values."""
        return data

    def dedupe_key(self, source: str | None) -> str:
        if self.url:
            return "u:" + url_hash(self.url)
        basis = f"{source}|{self.title}|{self.price}|{self.date}"
        return "h:" + hashlib.sha256(basis.encode()).hexdigest()[:32]


def register[T: type[BaseRecord]](cls: T) -> T:
    _REGISTRY[cls.name] = cls
    return cls


def get_schema(name: str) -> type[BaseRecord]:
    _load()
    if name not in _REGISTRY:
        raise KeyError(f"unknown schema {name!r}; known: {sorted(_REGISTRY)}")
    return _REGISTRY[name]


def schema_names() -> list[str]:
    _load()
    return sorted(_REGISTRY)


def all_schemas() -> list[type[BaseRecord]]:
    _load()
    return list(_REGISTRY.values())


_loaded = False


def _load() -> None:
    """Import built-in schema plugins, then any extra plugin modules from CARSTAT_PLUGINS
    (comma-separated module paths). A plugin module registers schemas with @register and site
    mappings with @site_mapping; adding a data type never touches core code."""
    global _loaded
    if _loaded:
        return
    _loaded = True
    import importlib
    import os

    import carstat.normalize.schemas  # noqa: F401  (registers built-ins)

    for mod in filter(None, (m.strip() for m in os.environ.get("CARSTAT_PLUGINS", "").split(","))):
        importlib.import_module(mod)
