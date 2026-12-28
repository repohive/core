from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import AlertChannel
from .secrets import decrypt_secret

VALID_ALERT_EVENTS: tuple[str, ...] = (
    "run_failed",
    "approval_required",
    "rollback_executed",
    "kill_switch_toggled",
)

EVENT_LABELS: dict[str, str] = {
    "run_failed": "Run Failed",
    "approval_required": "Approval Required",
    "rollback_executed": "Rollback Executed",
    "kill_switch_toggled": "Kill Switch Toggled",
}

EVENT_COLORS: dict[str, int] = {
    "run_failed": 0xE03E3E,
    "approval_required": 0xD97706,
    "rollback_executed": 0x2563EB,
    "kill_switch_toggled": 0xDC2626,
}


def mask_webhook_url(url: str) -> str:
    parsed = urlparse(url)
    host = parsed.netloc or ""
    path = parsed.path or ""
    tail = path[-6:] if len(path) > 6 else "****"
    return f"{parsed.scheme or 'https'}://{host}/...{tail}"


def build_slack_payload(
    event_type: str, title: str, summary: str, url: str | None = None
) -> dict[str, Any]:
    label = EVENT_LABELS.get(event_type, event_type.replace("_", " ").title())
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": f"[RepoHive] {title}"[:150]},
        },
        {
            "type": "section",
            "fields": [
                {"type": "mrkdwn", "text": f"*Event:*\n{label}"},
                {
                    "type": "mrkdwn",
                    "text": f"*Time (UTC):*\n{datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S UTC')}",
                },
            ],
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": summary[:2800]},
        },
    ]
    if url:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Open in RepoHive"},
                        "url": url,
                    }
                ],
            }
        )
    return {"text": f"[RepoHive] {title}: {summary}", "blocks": blocks}


def build_discord_payload(
    event_type: str, title: str, summary: str, url: str | None = None
) -> dict[str, Any]:
    label = EVENT_LABELS.get(event_type, event_type.replace("_", " ").title())
    embed: dict[str, Any] = {
        "title": f"[RepoHive] {title}"[:256],
        "description": summary[:4000],
        "color": EVENT_COLORS.get(event_type, 0x4F46E5),
        "fields": [{"name": "Event", "value": label, "inline": True}],
        "timestamp": datetime.now(UTC).isoformat(),
        "footer": {"text": "RepoHive Incident Alerts"},
    }
    if url:
        embed["url"] = url
    return {"content": f"**{label}**: {title}", "embeds": [embed]}


def format_alert_payload(
    provider: str, event_type: str, title: str, summary: str, url: str | None = None
) -> dict[str, Any]:
    if provider == "discord":
        return build_discord_payload(event_type, title, summary, url)
    return build_slack_payload(event_type, title, summary, url)


async def deliver_alert_to_channel(
    channel: AlertChannel,
    *,
    secret_key: str,
    event_type: str,
    title: str,
    summary: str,
    url: str | None = None,
    http_client: Any | None = None,
) -> tuple[bool, str | None]:
    """Send one formatted alert payload to a single channel and update its delivery status."""
    import httpx

    now = datetime.now(UTC)
    try:
        webhook_url = decrypt_secret(
            secret_key, channel.tenant_id, "alert_webhook_url", channel.webhook_url_encrypted
        )
        if not webhook_url:
            raise ValueError("Webhook URL could not be decrypted")
        payload = format_alert_payload(channel.provider, event_type, title, summary, url)
        if http_client is not None:
            resp = await http_client.post(webhook_url, json=payload, timeout=10.0)
        else:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(webhook_url, json=payload)
        channel.last_sent_at = now
        if 200 <= resp.status_code < 300:
            channel.last_status = "ok"
            channel.last_error = None
            return True, None
        err = f"HTTP {resp.status_code}: {(resp.text or '')[:240]}"
        channel.last_status = "error"
        channel.last_error = err
        return False, err
    except Exception as exc:
        err = f"{type(exc).__name__}: {str(exc)[:240]}"
        channel.last_sent_at = now
        channel.last_status = "error"
        channel.last_error = err
        return False, err


async def send_incident_alert(
    s: AsyncSession,
    tenant_id: UUID,
    event_type: str,
    title: str,
    summary: str,
    url: str | None = None,
    *,
    secret_key: str,
    http_client: Any | None = None,
) -> int:
    """Deliver an incident alert to all matching enabled channels without raising."""
    try:
        channels = (
            await s.scalars(
                select(AlertChannel).where(
                    AlertChannel.tenant_id == tenant_id,
                    AlertChannel.enabled.is_(True),
                )
            )
        ).all()
        sent = 0
        for ch in channels:
            events = ch.events or []
            if event_type not in events:
                continue
            ok, _ = await deliver_alert_to_channel(
                ch,
                secret_key=secret_key,
                event_type=event_type,
                title=title,
                summary=summary,
                url=url,
                http_client=http_client,
            )
            if ok:
                sent += 1
        return sent
    except Exception:
        return 0
