from __future__ import annotations

from datetime import datetime
from typing import Literal
from urllib.parse import urlparse
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field
from repohive_billing import FeatureKey
from repohive_contracts.core import Contract
from repohive_db import AlertChannel
from repohive_db.alerts import (
    VALID_ALERT_EVENTS,
    deliver_alert_to_channel,
    mask_webhook_url,
    validate_alert_webhook_url,
)
from repohive_db.secrets import decrypt_secret, encrypt_secret
from sqlalchemy import desc

from .control_plane import _actor_info, record_audit_log, require_feature
from .runtime import Session, lookup, require_owner, scoped, workspace_access

router = APIRouter(
    prefix="/api/v1/alerts/channels",
    dependencies=[Depends(workspace_access), require_feature(FeatureKey.OPS_SLACK_ALERTS)],
    tags=["alerts"],
)

AlertProvider = Literal["slack", "discord"]


class AlertChannelDTO(Contract):
    id: UUID
    provider: str
    name: str
    webhook_url_masked: str
    events: list[str]
    enabled: bool
    last_status: str | None = None
    last_error: str | None = None
    last_sent_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class CreateAlertChannelInput(Contract):
    provider: AlertProvider
    name: str = Field(min_length=1, max_length=120)
    webhook_url: str = Field(min_length=10, max_length=2000)
    events: list[str] = Field(default_factory=lambda: list(VALID_ALERT_EVENTS))
    enabled: bool = True


class UpdateAlertChannelInput(Contract):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    webhook_url: str | None = Field(default=None, min_length=10, max_length=2000)
    events: list[str] | None = None
    enabled: bool | None = None


class TestAlertResultDTO(Contract):
    ok: bool
    channel_id: UUID
    provider: str
    status: str
    error: str | None = None


def _validate_webhook_url(url: str, provider: str | None = None) -> str:
    try:
        return validate_alert_webhook_url(url, provider, check_dns=False)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _validate_events(events: list[str]) -> list[str]:
    deduped = list(dict.fromkeys(e.strip() for e in events if e.strip()))
    invalid = [e for e in deduped if e not in VALID_ALERT_EVENTS]
    if invalid:
        raise HTTPException(
            422,
            f"Unsupported alert event(s): {', '.join(invalid)}. "
            f"Allowed: {', '.join(VALID_ALERT_EVENTS)}",
        )
    if not deduped:
        raise HTTPException(422, "Select at least one alert event")
    return deduped


def _to_dto(ch: AlertChannel, secret_key: str) -> AlertChannelDTO:
    try:
        raw = decrypt_secret(
            secret_key, ch.tenant_id, "alert_webhook_url", ch.webhook_url_encrypted
        )
        masked = mask_webhook_url(raw) if raw else "https://.../****"
    except Exception:
        masked = "https://.../****"
    return AlertChannelDTO(
        id=ch.id,
        provider=ch.provider,
        name=ch.name,
        webhook_url_masked=masked,
        events=list(ch.events or []),
        enabled=ch.enabled,
        last_status=ch.last_status,
        last_error=ch.last_error,
        last_sent_at=ch.last_sent_at,
        created_at=ch.created_at,
        updated_at=ch.updated_at,
    )


@router.get("", response_model=list[AlertChannelDTO])
async def list_alert_channels(request: Request, s: Session):
    secret_key = request.app.state.settings.repohive_secret_key.get_secret_value()
    rows = (
        await s.scalars(scoped(s, AlertChannel).order_by(desc(AlertChannel.created_at)))
    ).all()
    return [_to_dto(row, secret_key) for row in rows]


@router.post("", response_model=AlertChannelDTO, status_code=201, dependencies=[require_owner])
async def create_alert_channel(data: CreateAlertChannelInput, request: Request, s: Session):
    tid = s.info["tenant_id"]
    secret_key = request.app.state.settings.repohive_secret_key.get_secret_value()
    url = _validate_webhook_url(data.webhook_url, data.provider)
    events = _validate_events(data.events)

    channel = AlertChannel(
        tenant_id=tid,
        provider=data.provider,
        name=data.name.strip(),
        webhook_url_encrypted=encrypt_secret(secret_key, tid, "alert_webhook_url", url),
        events=events,
        enabled=data.enabled,
    )
    s.add(channel)
    await s.flush()

    uid, email = await _actor_info(request, s)
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="alerts.channel_created",
        resource_type="alert_channel",
        resource_id=str(channel.id),
        summary=f"Created {channel.provider} alert channel '{channel.name}'",
        metadata={"provider": channel.provider, "events": events},
    )
    return _to_dto(channel, secret_key)


@router.patch("/{channel_id}", response_model=AlertChannelDTO, dependencies=[require_owner])
async def update_alert_channel(
    channel_id: UUID, data: UpdateAlertChannelInput, request: Request, s: Session
):
    tid = s.info["tenant_id"]
    secret_key = request.app.state.settings.repohive_secret_key.get_secret_value()
    channel = await lookup(s, AlertChannel, channel_id)
    if data.name is not None:
        channel.name = data.name.strip()
    if data.webhook_url is not None:
        url = _validate_webhook_url(data.webhook_url, row.provider)
        channel.webhook_url_encrypted = encrypt_secret(
            secret_key, tid, "alert_webhook_url", url
        )
    if data.events is not None:
        channel.events = _validate_events(data.events)
    if data.enabled is not None:
        channel.enabled = data.enabled
    await s.flush()
    await s.refresh(channel)

    uid, email = await _actor_info(request, s)
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="alerts.channel_updated",
        resource_type="alert_channel",
        resource_id=str(channel.id),
        summary=f"Updated {channel.provider} alert channel '{channel.name}'",
        metadata={"enabled": channel.enabled, "events": channel.events},
    )
    return _to_dto(channel, secret_key)


@router.delete("/{channel_id}", dependencies=[require_owner])
async def delete_alert_channel(channel_id: UUID, request: Request, s: Session):
    channel = await lookup(s, AlertChannel, channel_id)
    name = channel.name
    provider = channel.provider
    await s.delete(channel)
    await s.flush()

    uid, email = await _actor_info(request, s)
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="alerts.channel_deleted",
        resource_type="alert_channel",
        resource_id=str(channel_id),
        summary=f"Deleted {provider} alert channel '{name}'",
        metadata={"provider": provider},
    )
    return {"status": "deleted", "id": str(channel_id)}


@router.post("/{channel_id}/test", response_model=TestAlertResultDTO, dependencies=[require_owner])
async def test_alert_channel(channel_id: UUID, request: Request, s: Session):
    secret_key = request.app.state.settings.repohive_secret_key.get_secret_value()
    channel = await lookup(s, AlertChannel, channel_id)
    http_client = getattr(request.app.state, "alerts_http", None)
    dashboard_url = request.app.state.settings.dashboard_url.rstrip("/")
    ok, error = await deliver_alert_to_channel(
        channel,
        secret_key=secret_key,
        event_type="run_failed",
        title="Test Incident Alert",
        summary=(
            f"This is a test notification from RepoHive to verify your {channel.provider} "
            f"webhook channel '{channel.name}'."
        ),
        url=f"{dashboard_url}/dashboard/alerts",
        http_client=http_client,
    )
    await s.flush()
    return TestAlertResultDTO(
        ok=ok,
        channel_id=channel.id,
        provider=channel.provider,
        status=channel.last_status or ("ok" if ok else "error"),
        error=error,
    )
