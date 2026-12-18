from __future__ import annotations

import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from functools import lru_cache
from uuid import UUID

from sqlalchemy import String, bindparam, event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


class Database:
    def __init__(self, url: str) -> None:
        self.engine = create_async_engine(url, pool_pre_ping=True)
        if self.engine.dialect.name == "sqlite":

            @event.listens_for(self.engine.sync_engine, "connect")
            def enable_foreign_keys(connection, _) -> None:
                connection.execute("PRAGMA foreign_keys=ON")

        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    @asynccontextmanager
    async def raw_session(self) -> AsyncGenerator[AsyncSession, None]:
        async with self.sessions.begin() as session:
            yield session

    @asynccontextmanager
    async def tenant_session(self, tenant_id: UUID) -> AsyncGenerator[AsyncSession, None]:
        tenant_id = UUID(str(tenant_id))
        async with self.sessions.begin() as session:
            if self.engine.dialect.name == "postgresql":
                # SET LOCAL does not accept a prepared-statement parameter in PostgreSQL.
                await session.execute(
                    text("SET LOCAL app.tenant_id = :tenant_id").bindparams(
                        bindparam("tenant_id", type_=String(), literal_execute=True)
                    ),
                    {"tenant_id": str(tenant_id)},
                )
            session.info["tenant_id"] = tenant_id
            yield session


@lru_cache(maxsize=1)
def default_database() -> Database:
    return Database(os.environ["DATABASE_URL"])


@asynccontextmanager
async def tenant_session(tenant_id: UUID) -> AsyncGenerator[AsyncSession, None]:
    async with default_database().tenant_session(tenant_id) as session:
        yield session
