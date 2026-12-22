"""Per-domain route memory. Postgres store: carstat.storage.profiles. JSON/memory stores: CLI without DB, tests."""

from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, Field

from carstat.core.models import Route


class SiteProfile(BaseModel):
    domain: str
    winning_route: Route | None = None
    needs_stealth: bool = False
    selectors: dict[str, str] = Field(default_factory=dict)
    apianything: dict[str, Any] | None = None  # {"site": ..., "op": ...} that worked
    last_success_at: datetime | None = None
    last_failure_at: datetime | None = None
    last_probe_at: datetime | None = None  # last run that started from the cheapest rung
    failure_count: int = 0  # consecutive
    last_block_reason: str | None = None
    # Per-domain politeness overrides (None = pool defaults); set via PATCH /v1/sites/{domain}
    rate_per_min: int | None = None
    max_concurrency: int | None = None
    # site + query without a URL: the site's search page, "{query}" is replaced (found or set via PATCH)
    search_url: str | None = None
    search_url_unusable: bool = False  # its search page bounced to the front page: browse links instead
    # a page holding the site's own search form that worked (filled again for every query)
    search_form_page: str | None = None
    # the site's own data call that answered a search (url, method, post; "{query}" where the words were):
    # learned from a browser page, kept for api-anything to learn or for a person to check
    data_call: dict[str, Any] | None = None
    # routes a person approved for this site (route keys like "search_url:<template>", "form:<page>", "browse");
    # a site+query run over any other route is held for review (the route is locked once confirmed)
    confirmed_routes: list[str] = Field(default_factory=list)
    skip_checks: list[str] = Field(default_factory=list)  # checks a person turned off for this site ("count")
    # extraction v2: CSS recipes Claude wrote for this site's listing layouts (newest first, a few kept); run
    # without the model on every later page, re-learned when none passes validation
    extract_recipes: list[dict[str, Any]] = Field(default_factory=list)


class ProfileStore(Protocol):
    async def get(self, domain: str) -> SiteProfile | None: ...
    async def put(self, profile: SiteProfile) -> None: ...


class MemoryProfileStore:
    def __init__(self) -> None:
        self._d: dict[str, SiteProfile] = {}

    async def get(self, domain: str) -> SiteProfile | None:
        p = self._d.get(domain)
        return p.model_copy(deep=True) if p else None

    async def put(self, profile: SiteProfile) -> None:
        self._d[profile.domain] = profile.model_copy(deep=True)


class JsonProfileStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        return dict(json.loads(self.path.read_text() or "{}"))

    async def get(self, domain: str) -> SiteProfile | None:
        raw = self._load().get(domain)
        return SiteProfile.model_validate(raw) if raw else None

    async def put(self, profile: SiteProfile) -> None:
        with self._lock:
            data = self._load()
            data[profile.domain] = profile.model_dump(mode="json")
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
            tmp.replace(self.path)
