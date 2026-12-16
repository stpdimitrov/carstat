from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine, pool

from carstat.config import Settings
from carstat.storage.db import normalize_url
from carstat.storage.models import Base

config = context.config
url = config.attributes.get("url") or normalize_url(Settings().database_url)
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(url, poolclass=pool.NullPool)  # psycopg 3 does sync too
    with engine.connect() as conn:
        context.configure(connection=conn, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
