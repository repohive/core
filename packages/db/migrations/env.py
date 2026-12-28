from __future__ import annotations

import asyncio
import os

from alembic import context
from repohive_db.models import Base
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

url = (
    os.getenv("MIGRATION_DATABASE_URL")
    or os.getenv("DATABASE_URL")
    or context.config.get_main_option("sqlalchemy.url")
)


if not url:
    raise ValueError("A migration database URL is required")


def migrate(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


async def online(url: str) -> None:
    engine = create_async_engine(url, poolclass=pool.NullPool)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(migrate)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    context.configure(url=url, target_metadata=Base.metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    asyncio.run(online(url))
