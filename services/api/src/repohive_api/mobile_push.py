from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

import httpx
import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from pydantic import Field, field_validator
from repohive_contracts.core import Contract
from repohive_db import MobilePushToken
from sqlalchemy import desc
from sqlalchemy.ext.asyncio import AsyncSession

from .runtime import Session, scoped, workspace_access

router = APIRouter(
    prefix="/api/v1/mobile",
    tags=["mobile"],
    dependencies=[Depends(workspace_access)],
)

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
EXPO_TOKEN_RE = re.compile(r"^(?:ExponentPushToken|ExpoPushToken)\[[A-Za-z0-9._-]{8,256}\]$")


def mask_push_token(token: str) -> str:
    """Return a UI-safe masked preview of an Expo push token."""
    bracket = token.find("[")
    if bracket == -1 or not token.endswith("]"):
        return token[:6] + "..."
    prefix = token[: bracket + 1]
    inner = token[bracket + 1 : -1]
    if len(inner) <= 8:
        return f"{prefix}***]"
    return f"{prefix}{inner[:4]}...{inner[-4:]}]"


class PushTokenUpsertInput(Contract):
    token: str = Field(min_length=16, max_length=300)
    platform: Literal["ios", "android"]
    device_name: str | None = Field(default=None, max_length=120)

    @field_validator("token")
    @classmethod
    def validate_expo_token(cls, value: str) -> str:
        cleaned = value.strip()
        if not EXPO_TOKEN_RE.match(cleaned):
            raise ValueError(
                "Invalid Expo push token format; expected ExponentPushToken[...] or ExpoPushToken[...]"
            )
        return cleaned


class PushTokenDeleteInput(Contract):
    token: str | None = Field(default=None, max_length=300)
    id: UUID | None = None


class MobilePushTokenView(Contract):
    id: UUID
    platform: str
    device_name: str | None = None
    token_preview: str
    enabled: bool
    created_at: datetime
    updated_at: datetime


class MobilePushTokenListView(Contract):
    count: int
    enabled_count: int
    devices: list[MobilePushTokenView]


class PushTokenDeleteResult(Contract):
    deleted: int


def _to_view(row: MobilePushToken) -> MobilePushTokenView:
    return MobilePushTokenView(
        id=row.id,
        platform=row.platform,
        device_name=row.device_name,
        token_preview=mask_push_token(row.token),
        enabled=row.enabled,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@router.post("/push-tokens", response_model=MobilePushTokenView)
async def register_push_token(
    data: PushTokenUpsertInput,
    request: Request,
    s: Session,
) -> MobilePushTokenView:
    tid = s.info["tenant_id"]
    uid = getattr(request.state, "user_id", None)
    now = datetime.now(UTC)

    existing = await s.scalar(
        scoped(s, MobilePushToken).where(MobilePushToken.token == data.token)
    )
    if existing is not None:
        existing.platform = data.platform
        if data.device_name is not None:
            existing.device_name = data.device_name.strip() or None
        if uid is not None:
            existing.user_id = uid
        existing.enabled = True
        existing.updated_at = now
        await s.flush()
        return _to_view(existing)

    row = MobilePushToken(
        tenant_id=tid,
        user_id=uid,
        token=data.token,
        platform=data.platform,
        device_name=data.device_name.strip() if data.device_name else None,
        enabled=True,
    )
    s.add(row)
    await s.flush()
    return _to_view(row)


@router.get("/push-tokens", response_model=MobilePushTokenListView)
async def list_push_tokens(s: Session) -> MobilePushTokenListView:
    rows = (
        await s.scalars(
            scoped(s, MobilePushToken).order_by(desc(MobilePushToken.updated_at))
        )
    ).all()
    devices = [_to_view(r) for r in rows]
    enabled_count = sum(1 for r in rows if r.enabled)
    return MobilePushTokenListView(
        count=len(devices),
        enabled_count=enabled_count,
        devices=devices,
    )


@router.delete("/push-tokens", response_model=PushTokenDeleteResult)
async def delete_push_token(
    s: Session,
    token: Annotated[str | None, Query()] = None,
    token_id: Annotated[UUID | None, Query(alias="id")] = None,
    payload: Annotated[PushTokenDeleteInput | None, Body()] = None,
) -> PushTokenDeleteResult:
    target_token = token or (payload.token if payload else None)
    target_id = token_id or (payload.id if payload else None)
    if not target_token and not target_id:
        raise HTTPException(422, "Provide either token or id to unregister")

    q = scoped(s, MobilePushToken)
    if target_id is not None:
        q = q.where(MobilePushToken.id == target_id)
    if target_token is not None:
        q = q.where(MobilePushToken.token == target_token.strip())

    rows = (await s.scalars(q)).all()
    for row in rows:
        await s.delete(row)
    await s.flush()
    return PushTokenDeleteResult(deleted=len(rows))


async def send_tenant_push(
    s: AsyncSession,
    *,
    title: str,
    body: str,
    channel_id: Literal["approvals", "runs", "alerts"] = "runs",
    data: dict[str, Any] | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> int:
    """
    Best-effort Expo Push Notification sender for all enabled devices in the
    current tenant. No-op when no tokens are registered; never raises on
    network or upstream Expo errors.
    """
    tokens = (
        await s.scalars(
            scoped(s, MobilePushToken)
            .where(MobilePushToken.enabled.is_(True))
            .with_only_columns(MobilePushToken.token)
        )
    ).all()
    if not tokens:
        return 0

    priority = "high" if channel_id in {"approvals", "alerts"} else "default"
    messages = [
        {
            "to": tok,
            "title": title,
            "body": body,
            "sound": "default",
            "channelId": channel_id,
            "priority": priority,
            "data": data or {},
        }
        for tok in tokens
    ]

    try:
        if http_client is not None:
            resp = await http_client.post(
                EXPO_PUSH_URL,
                json=messages,
                headers={"Accept": "application/json", "Content-Type": "application/json"},
                timeout=3.0,
            )
            resp.raise_for_status()
        else:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.post(
                    EXPO_PUSH_URL,
                    json=messages,
                    headers={"Accept": "application/json", "Content-Type": "application/json"},
                )
                resp.raise_for_status()
        return len(messages)
    except Exception as exc:
        structlog.get_logger().warning(
            "mobile_push.send_failed",
            channel=channel_id,
            count=len(messages),
            error=str(exc),
        )
        return 0
