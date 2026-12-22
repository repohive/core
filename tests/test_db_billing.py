from __future__ import annotations

import os
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from cryptography.exceptions import InvalidTag
from pydantic import SecretStr
from repohive_billing import StripeBillingService, UsageMeter, check_entitlements
from repohive_billing.stripe_service import BillingPriceError
from repohive_contracts import Plan
from repohive_db import (
    AgentRun,
    Base,
    Database,
    GithubInstallation,
    ProviderKey,
    Repository,
    Tenant,
)
from repohive_llm import ProviderKeyVault
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError


@pytest.fixture
async def db():
    store = Database("sqlite+aiosqlite:///:memory:")
    async with store.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield store
    await store.engine.dispose()


async def test_ledger_retry_and_tenant_foreign_keys(db):
    first, second = uuid4(), uuid4()
    async with db.tenant_session(first) as session:
        session.add_all([Tenant(id=t, slug=str(t)) for t in (first, second)])
        await session.flush()
        install = GithubInstallation(
            tenant_id=first, github_id=1, account_login="acme", permissions={}
        )
        session.add(install)
        await session.flush()
        repo = Repository(
            tenant_id=first,
            installation_id=install.id,
            github_id=5,
            full_name="acme/repo",
            default_branch="main",
            is_private=False,
        )
        session.add(repo)
        await session.flush()
        run = AgentRun(
            tenant_id=first,
            repo_id=repo.id,
            workflow_id="workflow",
            agent="fix",
            trigger="label",
            base_sha="a" * 40,
        )
        session.add(run)
        await session.flush()
        meter = UsageMeter(session)
        for _ in range(2):
            await meter.record(
                run.id,
                "step/1",
                prompt_tokens=10,
                completion_tokens=3,
                cost_usd=Decimal("0.002541"),
            )
        summary = await meter.monthly_summary(datetime.now(UTC))
        assert (summary.tokens_in, summary.tokens_out, summary.cost_usd) == (
            10,
            3,
            Decimal("0.002541"),
        )
    with pytest.raises(IntegrityError):
        async with db.tenant_session(second) as session:
            session.add(
                Repository(
                    tenant_id=second,
                    installation_id=install.id,
                    github_id=5,
                    full_name="acme/repo",
                    default_branch="main",
                    is_private=False,
                )
            )


async def test_vault_tenant_context(db):
    first, second = uuid4(), uuid4()
    async with db.tenant_session(first) as session:
        session.add_all([Tenant(id=t, slug=str(t)) for t in (first, second)])
    vault = ProviderKeyVault(db, {"v1": os.urandom(32)}, "v1")
    await vault.put(first, "openai", SecretStr("customer-key"))
    assert (await vault.resolve(first, "openai")).get_secret_value() == "customer-key"
    assert await vault.resolve(second, "openai") is None
    async with db.tenant_session(first) as session:
        row = (await session.scalars(select(ProviderKey))).one()
        assert b"customer-key" not in row.ciphertext
        session.add(
            ProviderKey(
                tenant_id=second, provider="openai", ciphertext=row.ciphertext, key_version="v1"
            )
        )
    with pytest.raises(InvalidTag):
        await vault.resolve(second, "openai")


async def test_entitlements_and_self_hosted(db, monkeypatch):
    args = dict(private=True, byok=True, active=0, sandbox_seconds=0)
    with pytest.raises(PermissionError):
        check_entitlements(Plan.FREE, "build", **args)
    check_entitlements(Plan.TEAM, "build", **args)
    # Cloud Free allows bring-your-own LLM keys on public repositories.
    monkeypatch.setenv("SELF_HOSTED", "false")
    check_entitlements(
        Plan.FREE,
        "fix",
        private=False,
        byok=True,
        active=0,
        sandbox_seconds=0,
    )
    monkeypatch.setenv("SELF_HOSTED", "true")
    check_entitlements(Plan.FREE, "build", **args)
    billing = StripeBillingService(db, {}, dashboard_url="https://dashboard.example")
    assert (await billing.checkout(uuid4(), Plan.TEAM, uuid4())).self_hosted
    assert await billing.portal(uuid4()) is None


@pytest.mark.skipif(
    not os.getenv("TEST_POSTGRES_URL"), reason="Requires migrated non-superuser PostgreSQL database"
)
async def test_postgres_rls_owner_and_pool_reset():
    db = Database(os.environ["TEST_POSTGRES_URL"])
    ids = [uuid4(), uuid4()]
    try:
        for tenant_id in ids:
            async with db.tenant_session(tenant_id) as session:
                session.add(Tenant(id=tenant_id, slug=str(tenant_id)))
                await session.flush()
                session.add(
                    GithubInstallation(
                        tenant_id=tenant_id,
                        github_id=tenant_id.int >> 68,
                        account_login="acme",
                        permissions={},
                    )
                )
        for tenant_id in ids:
            async with db.tenant_session(tenant_id) as session:
                assert (await session.scalars(select(Tenant.id))).all() == [tenant_id]
                assert (await session.scalars(select(GithubInstallation.tenant_id))).all() == [
                    tenant_id
                ]
                forced = await session.scalars(
                    text(
                        "SELECT relname FROM pg_class WHERE relrowsecurity AND relforcerowsecurity"
                    )
                )
                forced_tables = set(forced)
                tenant_tables = {
                    table.name
                    for table in Base.metadata.sorted_tables
                    if table.name == "tenants" or "tenant_id" in table.c
                }
                assert tenant_tables <= forced_tables
                assert "admin_audit_logs" not in forced_tables
        with pytest.raises(DBAPIError):
            async with db.tenant_session(ids[0]) as session:
                session.add(
                    GithubInstallation(
                        tenant_id=ids[1], github_id=0, account_login="other", permissions={}
                    )
                )
        async with db.sessions() as session:
            assert not (await session.scalars(select(Tenant))).all()
    finally:
        for tenant_id in ids:
            async with db.tenant_session(tenant_id) as session:
                await session.execute(
                    GithubInstallation.__table__.delete().where(
                        GithubInstallation.tenant_id == tenant_id
                    )
                )
                await session.execute(Tenant.__table__.delete().where(Tenant.id == tenant_id))
        await db.engine.dispose()


async def test_stripe_signed_event_sync_replays_live_state(db, monkeypatch):
    import hashlib
    import hmac
    import json
    import time
    from unittest.mock import AsyncMock

    import stripe

    tenant_id = uuid4()
    async with db.tenant_session(tenant_id) as session:
        session.add(Tenant(id=tenant_id, slug="billed", stripe_customer_id="cus_test"))
    billing = StripeBillingService(
        db,
        {Plan.TEAM: "price_team"},
        api_key="test",
        webhook_secret="test_secret",
        dashboard_url="https://example.org",
    )
    subscription = {
        "id": "sub_test",
        "object": "subscription",
        "customer": "cus_test",
        "status": "active",
        "metadata": {"tenant_id": str(tenant_id)},
        "items": {"data": [{"price": {"id": "price_team"}}]},
    }
    event = {
        "id": "evt_test",
        "object": "event",
        "type": "customer.subscription.updated",
        "data": {"object": subscription},
    }
    body = json.dumps(event).encode()
    now = str(int(time.time()))
    sig = hmac.new(b"test_secret", now.encode() + b"." + body, hashlib.sha256).hexdigest()
    header = f"t={now},v1={sig}"
    page = stripe.ListObject.construct_from(
        {"object": "list", "data": [subscription], "has_more": False}, None
    )
    monkeypatch.setattr(billing.client.v1.subscriptions, "list_async", AsyncMock(return_value=page))
    with pytest.raises(stripe.SignatureVerificationError):
        await billing.sync_webhook(body + b" ", header)
    await billing.sync_webhook(body, header)
    async with db.tenant_session(tenant_id) as session:
        tenant = await session.get(Tenant, tenant_id)
        assert (tenant.plan, tenant.stripe_subscription_id) == (Plan.TEAM, "sub_test")
    # A duplicate mapping must leave the existing entitlement untouched.
    billing.prices[Plan.ENTERPRISE] = "price_team"
    with pytest.raises(BillingPriceError):
        await billing.sync_webhook(body, header)
    async with db.tenant_session(tenant_id) as session:
        tenant = await session.get(Tenant, tenant_id)
        assert (tenant.plan, tenant.stripe_subscription_id) == (Plan.TEAM, "sub_test")
    del billing.prices[Plan.ENTERPRISE]
    page.data = []
    await billing.sync_webhook(body, header)
    async with db.tenant_session(tenant_id) as session:
        tenant = await session.get(Tenant, tenant_id)
        assert (tenant.plan, tenant.stripe_subscription_id) == (Plan.FREE, None)


async def test_concurrent_slot_claim_and_retry(db):
    from repohive_billing import admit_run
    from repohive_contracts import RunStatus

    tid = uuid4()
    async with db.tenant_session(tid) as session:
        session.add(Tenant(id=tid, slug="tenant"))
        await session.flush()
        install = GithubInstallation(tenant_id=tid, github_id=4, account_login="a", permissions={})
        session.add(install)
        await session.flush()
        repo = Repository(
            tenant_id=tid,
            installation_id=install.id,
            github_id=1,
            full_name="a/b",
            default_branch="main",
            is_private=False,
            enabled=True,
        )
        session.add(repo)
        await session.flush()
        runs = [
            AgentRun(
                tenant_id=tid,
                repo_id=repo.id,
                workflow_id=str(uuid4()),
                agent="fix",
                trigger="label",
                base_sha="a" * 40,
            )
            for _ in range(2)
        ]
        session.add_all(runs)
        await session.flush()
        for _ in range(2):
            assert (await admit_run(session, runs[0].id, byok=False)).status == RunStatus.RUNNING
        with pytest.raises(PermissionError):
            await admit_run(session, runs[1].id, byok=False)


async def test_over_cap_legacy_repository_set_holds_new_worker_claim_without_trimming(db):
    from repohive_billing import admit_run
    from repohive_billing.repository_quota import RepositoryLimitReached
    from repohive_contracts import RunStatus

    tid = uuid4()
    async with db.tenant_session(tid) as s:
        s.add(Tenant(id=tid, slug="legacy-repository-limit"))
        await s.flush()
        installation = GithubInstallation(tenant_id=tid, github_id=555, account_login="org", permissions={})
        s.add(installation)
        await s.flush()
        repos = [
            Repository(tenant_id=tid, installation_id=installation.id, github_id=i,
                       full_name=f"org/r{i}", default_branch="main", is_private=False, enabled=True)
            for i in range(1, 4)
        ]
        s.add_all(repos)
        await s.flush()
        queued, prior = (
            AgentRun(tenant_id=tid, repo_id=repos[0].id, workflow_id=str(uuid4()), agent="fix",
                     trigger="manual", base_sha="a" * 40, status=status)
            for status in (RunStatus.QUEUED, RunStatus.RUNNING)
        )
        s.add_all([queued, prior])
        await s.flush()
        with pytest.raises(RepositoryLimitReached) as error:
            await admit_run(s, queued.id, byok=False, is_self_hosted=False)
        assert error.value.quota.active_repos == 3 and error.value.quota.max_repos == 2
        assert queued.status == RunStatus.QUEUED
        assert all(repo.enabled for repo in repos)
        assert (await admit_run(s, prior.id, byok=False, is_self_hosted=False)).status == RunStatus.RUNNING

        # No implicit cancellation. Once the selected set is valid and the prior
        # worker has completed, the ordinary admission path can claim work.
        repos[0].paused = True
        repos[2].enabled = False
        await s.flush()
        assert (await admit_run(s, prior.id, byok=False, is_self_hosted=False)).status == RunStatus.RUNNING
        prior.status = RunStatus.DONE
        await s.flush()
        with pytest.raises(PermissionError, match="Repository automation is paused"):
            await admit_run(s, queued.id, byok=False, is_self_hosted=False)
        assert queued.status == RunStatus.QUEUED and repos[0].enabled
        repos[0].paused = False
        await s.flush()
        assert (await admit_run(s, queued.id, byok=False, is_self_hosted=False)).status == RunStatus.RUNNING
