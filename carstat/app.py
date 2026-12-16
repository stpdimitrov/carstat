"""Wiring: settings -> adapters -> router (+ DB). Shared by CLI now, API/workers later."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from carstat.adapters.apianything import ApiAnything, CatalogAdapter, LearnAdapter
from carstat.adapters.base import Adapter
from carstat.adapters.scrapling import BrowserAdapter, HttpAdapter, StealthAdapter
from carstat.adapters.scrapling.sessions import BrowserSessions
from carstat.config import Settings, get_settings
from carstat.core.router import JsonProfileStore, ProfileStore, Router


@dataclass
class App:
    settings: Settings
    router: Router
    sessions: async_sessionmaker[AsyncSession] | None  # None = no DB (--no-db)
    apianything: ApiAnything | None = None


def build_adapters(s: Settings, aa: ApiAnything, browsers: BrowserSessions | None = None) -> list[Adapter]:
    adapters: list[Adapter] = [HttpAdapter(s), BrowserAdapter(s, browsers), StealthAdapter(s, browsers)]
    if s.apianything_enabled:
        adapters[:0] = [CatalogAdapter(aa), LearnAdapter(aa)]
    return adapters


@asynccontextmanager
async def build_app(
    settings: Settings | None = None, *, use_db: bool = True, warm_browsers: bool | None = None
) -> AsyncIterator[App]:
    """warm_browsers: keep per-site browser sessions open (workers). Default: settings.browser_sessions."""
    s = settings or get_settings()
    aa = ApiAnything(s)
    browsers = BrowserSessions(s) if (s.browser_sessions if warm_browsers is None else warm_browsers) else None
    engine = None
    sessions = None
    profiles: ProfileStore
    if use_db:
        from carstat.storage.db import make_engine, make_sessionmaker
        from carstat.storage.profiles import PgProfileStore

        engine = make_engine(s.database_url)
        sessions = make_sessionmaker(engine)
        profiles = PgProfileStore(sessions)
    else:
        profiles = JsonProfileStore(s.profiles_file)
    try:
        router = Router(build_adapters(s, aa, browsers), profiles, reprobe_after=s.reprobe_after)
        yield App(s, router, sessions, aa if s.apianything_enabled else None)
    finally:
        if browsers is not None:
            await browsers.aclose()
        aa.close()
        if engine is not None:
            await engine.dispose()
