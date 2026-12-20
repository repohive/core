import hashlib
import hmac
import json

import httpx
from conftest import ACTOR, INSTALL, ISSUE, REPO
from test_api_webhooks import EVENT

SECRET = "tenant-secret"


async def _hook(client, event, payload, delivery, secret=SECRET):
    body = json.dumps(payload).encode()
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return await client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Event": event,
            "X-GitHub-Delivery": delivery,
            "X-Hub-Signature-256": "sha256=" + digest,
        },
    )


async def _tenant_client(platform, email):
    transport = platform.client._transport
    client = httpx.AsyncClient(base_url="http://test", transport=transport)
    r = await client.post(
        "/api/v1/auth/signup",
        json={"email": email, "password": "correct-horse", "name": "Owner"},
    )
    assert r.status_code == 201, r.text
    client.headers["Authorization"] = "Bearer " + r.json()["access_token"]
    r = await client.put("/api/v1/settings/github", json={"github_webhook_secret": SECRET})
    assert r.status_code == 200, r.text
    return client


async def _enable_repo(client):
    r = await _hook(
        client,
        "installation",
        dict(action="created", installation=INSTALL, sender=ACTOR, repositories=[REPO]),
        "install-1",
    )
    assert r.status_code == 200, r.text
    repos = (await client.get("/api/v1/repos")).json()
    assert len(repos) == 1
    repo = repos[0]
    body = {k: v for k, v in repo.items() if k not in {"id", "tenant_id"}}
    r = await client.post("/api/v1/repos", json=body | {"enabled": True})
    assert r.status_code == 200, r.text
    return repo["tenant_id"]


async def test_webhook_dispatch_uses_the_workspace_tenant(platform):
    client = await _tenant_client(platform, "owner@example.com")
    tenant_id = await _enable_repo(client)
    assert tenant_id != "00000000-0000-0000-0000-000000000001"
    r = await _hook(client, "issues", dict(EVENT, action="opened", issue=ISSUE), "issue-1")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "queued"
    runs = (await client.get("/api/v1/runs")).json()
    assert len(runs) == 1
    started = list(platform.starter.runs.values())
    assert [str(ref.tenant_id) for ref in started] == [tenant_id]
    # GitHub redelivery of the same event is a duplicate and stays successful.
    r = await _hook(client, "issues", dict(EVENT, action="opened", issue=ISSUE), "issue-1")
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "duplicate"}


async def test_pending_dispatch_is_retried_for_non_default_tenant(platform, monkeypatch):
    from repohive_api.app import dispatch_pending

    client = await _tenant_client(platform, "owner2@example.com")
    await _enable_repo(client)
    start = platform.starter.start

    async def unavailable(workflow_id, ref):
        raise ConnectionError("temporal down")

    monkeypatch.setattr(platform.starter, "start", unavailable)
    r = await _hook(client, "issues", dict(EVENT, action="opened", issue=ISSUE), "issue-2")
    assert r.status_code == 503, r.text
    assert platform.starter.runs == {}
    monkeypatch.setattr(platform.starter, "start", start)
    await dispatch_pending(platform.app)
    assert len(platform.starter.runs) == 1
    await dispatch_pending(platform.app)
    assert len(platform.starter.runs) == 1
