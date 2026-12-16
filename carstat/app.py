"""Wiring: settings -> adapters -> router. Shared by CLI now, API/workers later."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from carstat.adapters.apianything import ApiAnything, CatalogAdapter, LearnAdapter
from carstat.adapters.base import Adapter
from carstat.adapters.scrapling import BrowserAdapter, HttpAdapter, StealthAdapter
from carstat.config import Settings, get_settings
from carstat.core.router import JsonProfileStore, Router


@contextmanager
def build_router(settings: Settings | None = None) -> Iterator[Router]:
    s = settings or get_settings()
    aa = ApiAnything(s)
    adapters: list[Adapter] = [HttpAdapter(s), BrowserAdapter(s), StealthAdapter(s)]
    if s.apianything_enabled:
        adapters[:0] = [CatalogAdapter(aa), LearnAdapter(aa)]
    try:
        yield Router(adapters, JsonProfileStore(s.profiles_file), reprobe_after=s.reprobe_after)
    finally:
        aa.close()
