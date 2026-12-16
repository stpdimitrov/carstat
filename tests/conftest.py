from pathlib import Path

import pytest

FIX = Path(__file__).parent / "fixtures"


@pytest.fixture
def fixture_html():
    def load(name: str) -> bytes:
        return (FIX / name).read_bytes()

    return load


# ---- Postgres (set CARSTAT_TEST_DATABASE_URL; CI provides a service container) ----------------------
import os  # noqa: E402

import pytest_asyncio  # noqa: E402

PG_URL = os.environ.get("CARSTAT_TEST_DATABASE_URL")


@pytest.fixture(scope="session")
def pg_url():
    if not PG_URL:
        pytest.skip("CARSTAT_TEST_DATABASE_URL not set")
    from sqlalchemy import create_engine, text

    from carstat.storage.db import normalize_url
    from carstat.storage.migrate import upgrade

    eng = create_engine(normalize_url(PG_URL))
    with eng.begin() as c:
        c.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    eng.dispose()
    upgrade(PG_URL)
    return PG_URL


@pytest_asyncio.fixture
async def sessions(pg_url):
    from sqlalchemy import text

    from carstat.storage.db import make_engine, make_sessionmaker

    engine = make_engine(pg_url)
    async with engine.begin() as c:
        await c.execute(
            text(
                "TRUNCATE record_history, records, raw_responses, jobs, sites, api_keys, schedules"
                " RESTART IDENTITY CASCADE"
            )
        )
    yield make_sessionmaker(engine)
    await engine.dispose()


# ---- Redis (set CARSTAT_TEST_REDIS_URL; CI provides a service container) --------------------------
REDIS_URL = os.environ.get("CARSTAT_TEST_REDIS_URL")


@pytest_asyncio.fixture
async def redis():
    if not REDIS_URL:
        pytest.skip("CARSTAT_TEST_REDIS_URL not set")
    from redis.asyncio import Redis

    r = Redis.from_url(REDIS_URL)
    await r.flushdb()
    yield r
    await r.flushdb()
    await r.aclose()
