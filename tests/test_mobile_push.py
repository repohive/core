import json

import httpx
from repohive_api.mobile_push import mask_push_token, send_tenant_push


def test_mask_push_token():
    masked = mask_push_token("ExponentPushToken[abcdefgh12345678]")
    assert masked == "ExponentPushToken[abcd...5678]"
    assert "abcdefgh12345678" not in masked


async def test_push_token_crud_and_validation(platform):
    # Empty initially
    r = await platform.client.get("/api/v1/mobile/push-tokens")
    assert r.status_code == 200
    assert r.json() == {"count": 0, "enabled_count": 0, "devices": []}

    # Reject invalid token formats
    bad = await platform.client.post(
        "/api/v1/mobile/push-tokens",
        json={"token": "not-an-expo-token", "platform": "ios"},
    )
    assert bad.status_code == 422

    # Register valid ExponentPushToken
    tok = "ExponentPushToken[AbCdEfGh12345678]"
    r = await platform.client.post(
        "/api/v1/mobile/push-tokens",
        json={"token": tok, "platform": "ios", "device_name": "Tushar iPhone"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["platform"] == "ios"
    assert body["device_name"] == "Tushar iPhone"
    assert body["enabled"] is True
    assert body["token_preview"] == "ExponentPushToken[AbCd...5678]"
    token_id = body["id"]

    # Upsert same token updates device_name without duplicating
    r = await platform.client.post(
        "/api/v1/mobile/push-tokens",
        json={"token": tok, "platform": "android", "device_name": "Pixel 9"},
    )
    assert r.status_code == 200
    assert r.json()["id"] == token_id
    assert r.json()["platform"] == "android"
    assert r.json()["device_name"] == "Pixel 9"

    # List returns 1 masked device
    listed = (await platform.client.get("/api/v1/mobile/push-tokens")).json()
    assert listed["count"] == 1
    assert listed["enabled_count"] == 1
    assert listed["devices"][0]["id"] == token_id

    # Delete requires token or id
    missing = await platform.client.delete("/api/v1/mobile/push-tokens")
    assert missing.status_code == 422

    # Delete by token
    deleted = await platform.client.delete(
        "/api/v1/mobile/push-tokens", params={"token": tok}
    )
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": 1}

    after = (await platform.client.get("/api/v1/mobile/push-tokens")).json()
    assert after["count"] == 0


async def test_push_tokens_require_auth(platform):
    async with httpx.AsyncClient(
        base_url="http://test",
        transport=httpx.ASGITransport(app=platform.app),
    ) as anon:
        r = await anon.get("/api/v1/mobile/push-tokens")
        assert r.status_code == 401


async def test_send_tenant_push_noop_and_delivery_and_error_safety(platform):
    tid = platform.app.state.settings.default_tenant_id

    # No-op when no tokens exist (never calls HTTP)
    called = []

    def handler(req: httpx.Request) -> httpx.Response:
        called.append(json.loads(req.content))
        return httpx.Response(200, json={"data": [{"status": "ok"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
        async with platform.app.state.db.tenant_session(tid) as s:
            sent = await send_tenant_push(
                s, title="No-op", body="Nothing", channel_id="runs", http_client=mock_http
            )
            assert sent == 0
            assert called == []

        # Register a token and send
        tok = "ExpoPushToken[ZzYyXxWw98765432]"
        r = await platform.client.post(
            "/api/v1/mobile/push-tokens",
            json={"token": tok, "platform": "android"},
        )
        assert r.status_code == 200

        async with platform.app.state.db.tenant_session(tid) as s:
            sent = await send_tenant_push(
                s,
                title="Approval Required",
                body="acme/project needs approval",
                channel_id="approvals",
                data={"route": "/dashboard/approvals"},
                http_client=mock_http,
            )
            assert sent == 1
            assert len(called) == 1
            assert called[0][0]["to"] == tok
            assert called[0][0]["channelId"] == "approvals"
            assert called[0][0]["priority"] == "high"
            assert called[0][0]["data"] == {"route": "/dashboard/approvals"}

    # Upstream error is swallowed gracefully (returns 0, does not raise)
    def failing_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Expo unavailable")

    async with httpx.AsyncClient(transport=httpx.MockTransport(failing_handler)) as fail_http:
        async with platform.app.state.db.tenant_session(tid) as s:
            sent = await send_tenant_push(
                s, title="Alert", body="Test", channel_id="alerts", http_client=fail_http
            )
            assert sent == 0
