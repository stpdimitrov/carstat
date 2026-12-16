"""Adapter contract. Only adapters may import scrapling / api_anything."""

from __future__ import annotations

from typing import Protocol

from carstat.core.models import AdapterResult, FetchRequest, Route
from carstat.core.router.profiles import SiteProfile


class Adapter(Protocol):
    route: Route

    def skip_reason(self, req: FetchRequest, profile: SiteProfile | None) -> str | None:
        """None if this rung can run for the request, else why it can't."""
        ...

    async def run(self, req: FetchRequest, profile: SiteProfile | None) -> AdapterResult: ...
