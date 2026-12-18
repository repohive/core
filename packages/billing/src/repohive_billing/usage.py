from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from repohive_contracts.api import UsageSummary
from repohive_db.models import UsageLedger
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession


class UsageMeter:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.tenant_id: UUID = session.info["tenant_id"]

    async def record(
        self,
        run_id: UUID,
        event_key: str,
        *,
        sandbox_seconds: Decimal = Decimal(0),
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_usd: Decimal = Decimal(0),
        source: Literal["managed", "byok"] = "managed",
        runs: int = 0,
    ) -> None:
        quantities = {
            "sandbox_seconds": sandbox_seconds,
            "tokens_in": prompt_tokens,
            "tokens_out": completion_tokens,
            "cost_usd": cost_usd,
            "run": runs,
        }
        if (
            not event_key
            or source not in {"managed", "byok"}
            or any(q < 0 for q in quantities.values())
        ):
            raise ValueError("Invalid usage event")
        insert = (
            pg_insert if self.session.get_bind().dialect.name == "postgresql" else sqlite_insert
        )
        rows = [
            dict(
                tenant_id=self.tenant_id,
                run_id=run_id,
                event_key=f"{run_id}:{event_key}",
                source=source,
                meter=m,
                quantity=q,
            )
            for m, q in quantities.items()
            if q
        ]
        if rows:
            await self.session.execute(
                insert(UsageLedger)
                .values(rows)
                .on_conflict_do_nothing(index_elements=["tenant_id", "event_key", "meter"])
            )

    async def monthly_summary(self, month: datetime, *, managed_only: bool = False) -> UsageSummary:
        start = month.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = start.replace(year=start.year + (start.month == 12), month=start.month % 12 + 1)
        query = select(UsageLedger.meter, func.sum(UsageLedger.quantity)).where(
            UsageLedger.tenant_id == self.tenant_id, UsageLedger.at >= start, UsageLedger.at < end
        )
        if managed_only:
            query = query.where(UsageLedger.source == "managed")
        rows = await self.session.execute(query.group_by(UsageLedger.meter))
        quantities = {meter: quantity for meter, quantity in rows}
        return UsageSummary(
            **{meter: quantities.get(meter, 0) for meter in UsageSummary.model_fields}
        )
