"""Isolated PostgreSQL quota/installation fences; use the existing migrated RLS test database."""
import asyncio
import hashlib
import hmac
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from repohive_api import webhooks
from repohive_api.app import create_app
from repohive_api.repo_activation import check_activation, locked_repository_grant, locked_workspace
from repohive_api.runtime import ApiDependencies
from repohive_api.settings import ApiSettings
from repohive_api.webhooks import sync_installation
from repohive_contracts import Plan
from repohive_contracts.webhooks import InstallationPayload
from repohive_db import Database, GithubInstallation, Repository, Tenant, WebhookDelivery
from sqlalchemy import delete, text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_POSTGRES_URL"), reason="Requires disposable migrated PostgreSQL FORCE RLS database"
)


@pytest.fixture
async def pg_cap():
    db = Database(os.environ["TEST_POSTGRES_URL"])
    tid = uuid4()
    github_id = tid.int % (2**61) + 1024
    try:
        async with db.tenant_session(tid) as s:
            s.add(Tenant(id=tid, slug=f"repo-quota-{tid}"))
            await s.flush()
            grant = GithubInstallation(tenant_id=tid, github_id=github_id, account_login="org", permissions={})
            s.add(grant)
            await s.flush()
            ids = [uuid4() for _ in range(4)]
            s.add_all([
                Repository(
                    id=rid, tenant_id=tid, installation_id=grant.id, github_id=i, full_name=f"org/repo-{i}",
                    default_branch="main", is_private=False, enabled=i == 1,
                )
                for i, rid in enumerate(ids, 1)
            ])
        yield db, tid, ids, github_id
    finally:
        async with db.tenant_session(tid) as s:
            await s.execute(delete(WebhookDelivery).where(WebhookDelivery.tenant_id == tid))
            await s.execute(delete(Repository).where(Repository.tenant_id == tid))
            await s.execute(delete(GithubInstallation).where(GithubInstallation.tenant_id == tid))
            await s.execute(delete(Tenant).where(Tenant.id == tid))
        await db.engine.dispose()


request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=SimpleNamespace(self_hosted=False))))


async def _activate(db, tid, rid):
    async with db.tenant_session(tid) as s:
        tenant = await locked_workspace(s)
        repo, grant = await locked_repository_grant(s, rid)
        await check_activation(request, s, tenant, repo, grant)
        repo.enabled = True


async def _assert_writer_fenced(db, tid):
    # Use PostgreSQL's own lock timeout, not a timing assertion from SQLite.
    with pytest.raises(DBAPIError) as blocked:
        async with db.tenant_session(tid) as contender:
            await contender.execute(text("SET LOCAL lock_timeout = '250ms'"))
            await locked_workspace(contender)
    assert blocked.value.orig.sqlstate == "55P03"


async def test_postgres_last_slot_downgrade_and_installation_writer_fences(pg_cap):
    db, tid, ids, github_id = pg_cap

    async def choose(rid):
        try:
            await _activate(db, tid, rid)
        except HTTPException as exc:
            assert exc.status_code == 409 and exc.detail["code"] == "repo_limit_reached"
            return False
        return True

    assert sorted(await asyncio.gather(choose(ids[1]), choose(ids[2]))) == [False, True]

    async with db.tenant_session(tid) as s:
        (await locked_workspace(s)).plan = Plan.PRO
    async with db.tenant_session(tid) as s:
        (await locked_workspace(s)).plan = Plan.FREE
        await s.flush()
        await _assert_writer_fenced(db, tid)
    assert not await choose(ids[3])

    async with db.tenant_session(tid) as s:
        (await locked_workspace(s)).plan = Plan.PRO
    event = InstallationPayload.model_validate({
        "sender": {"id": 1, "login": "owner", "type": "User"}, "action": "suspend",
        "installation": {"id": github_id, "permissions": {}, "account": {"id": 2, "login": "org", "type": "Organization"}},
    })
    async with db.tenant_session(tid) as s:
        assert await sync_installation(s, event, request, hosted_app_configured=True)
        await _assert_writer_fenced(db, tid)
    with pytest.raises(HTTPException) as blocked:
        await _activate(db, tid, ids[3])
    assert blocked.value.status_code == 409
    assert blocked.value.detail["code"] == "repo_installation_unavailable"


async def test_postgres_two_signed_lifecycle_deliveries_do_not_upgrade_deadlock(pg_cap, monkeypatch):
    db, tid, _, github_id = pg_cap
    secret = "offline-quota-concurrency-fixture"
    reached = asyncio.Event()
    arrived = 0
    lifecycle = webhooks.sync_installation

    async def after_real_delivery_insert(*args, **kwargs):
        # Both real HTTP handlers have inserted distinct tenant FK rows and
        # hold KEY SHARE before either takes the lifecycle workspace fence.
        nonlocal arrived
        arrived += 1
        if arrived == 2:
            reached.set()
        await asyncio.wait_for(reached.wait(), timeout=5)
        return await lifecycle(*args, **kwargs)

    monkeypatch.setattr(webhooks, "sync_installation", after_real_delivery_insert)

    def reject_remote(_):
        pytest.fail("An already-linked signed lifecycle event must not contact GitHub")

    settings = ApiSettings(
        database_url=os.environ["TEST_POSTGRES_URL"],
        default_tenant_id=tid, github_webhook_secret=secret, temporal_host=None, seed_demo_data=False,
    )
    payload = json.dumps({
        "sender": {"id": 1, "login": "owner", "type": "User"}, "action": "suspend",
        "installation": {
            "id": github_id, "permissions": {}, "account": {"id": 2, "login": "org", "type": "Organization"}
        },
    }).encode()
    signature = "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    first, second = (str(uuid4()) for _ in range(2))

    async with httpx.AsyncClient(transport=httpx.MockTransport(reject_remote)) as github:
        app = create_app(settings, ApiDependencies(database=db, github_http_client=github))
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as api,
        ):
            async def deliver(delivery_id):
                return await api.post(
                    "/webhooks/github", content=payload,
                    headers={"X-Hub-Signature-256": signature, "X-GitHub-Event": "installation",
                             "X-GitHub-Delivery": delivery_id},
                )

            answers = await asyncio.wait_for(asyncio.gather(deliver(first), deliver(second)), timeout=12)
            assert [x.status_code for x in answers] == [200, 200]
            assert [x.json() for x in answers] == [{"status": "synced"}, {"status": "synced"}]
            duplicate = await deliver(first)
            assert duplicate.status_code == 200 and duplicate.json() == {"status": "duplicate"}
            assert arrived == 2
