"""SiteProfile persistence in the `sites` table."""

from __future__ import annotations

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from carstat.core.router.profiles import SiteProfile
from carstat.storage.models import Site


class PgProfileStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def get(self, domain: str) -> SiteProfile | None:
        async with self.sessions() as s:
            row = await s.get(Site, domain)
            return SiteProfile.model_validate(row.profile) if row else None

    async def put(self, profile: SiteProfile) -> None:
        values = {
            "domain": profile.domain,
            "profile": profile.model_dump(mode="json"),
            "winning_route": profile.winning_route.label if profile.winning_route else None,
            "needs_stealth": profile.needs_stealth,
            "failure_count": profile.failure_count,
        }
        stmt = insert(Site).values(**values)
        stmt = stmt.on_conflict_do_update(
            index_elements=[Site.domain],
            set_={k: stmt.excluded[k] for k in values if k != "domain"} | {"updated_at": stmt.excluded.updated_at},
        )
        async with self.sessions() as s, s.begin():
            await s.execute(stmt)
