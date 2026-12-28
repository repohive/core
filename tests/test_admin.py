import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlparse
from uuid import UUID, uuid4

import httpx
import pytest
from conftest import BASE, ISSUE
from repohive_api.app import create_app, dispatch_pending
from repohive_api.runtime import ApiDependencies
from repohive_api.settings import ApiSettings
from repohive_billing import UsageMeter, admit_run
from repohive_contracts import RunStatus
from repohive_contracts.workflow import JournalSeq
from repohive_db import (
    AdminAuditLog,
    AgentRun,
    Database,
    RunStep,
    Tenant,
    TenantMembership,
    User,
    UserSession,
    WorkspaceSettings,
)
from sqlalchemy import delete, null, select
from temporalio.service import RPCError, RPCStatusCode
from test_api_webhooks import EVENT

ADMIN = "/api/v1/admin"
AUTH = "/api/v1/auth"
EMAIL = "operator@example.com"


def client(platform):
    return httpx.AsyncClient(
        base_url="http://test", transport=httpx.ASGITransport(app=platform.app)
    )


async def signup(api, email):
    response = await api.post(
        f"{AUTH}/signup",
        json={
            "email": email,
            "password": "test-password",
            "name": "Operator",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


@pytest.fixture
async def admin(platform):
    platform.app.state.settings.admin_emails = [EMAIL]
    async with client(platform) as api:
        await signup(api, EMAIL)
        async with platform.app.state.db.raw_session() as s:
            u = await s.scalar(select(User).where(User.email == EMAIL))
            u.email_verified_at = datetime.now(UTC)
        yield api


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (" First , SECOND, ,", ["first", "second"]),
        (' [ " First ", "SECOND", " " ]', ["first", "second"]),
        ("", []),
    ],
)
def test_allowlist_settings(monkeypatch, value, expected):
    monkeypatch.setenv("REPOHIVE_ADMIN_LOGINS", value)
    monkeypatch.setenv("REPOHIVE_ADMIN_EMAILS", value)
    settings = ApiSettings()
    assert settings.admin_logins == settings.admin_emails == expected


def test_allowlist_ignores_unprefixed_environment(monkeypatch):
    monkeypatch.delenv("REPOHIVE_ADMIN_EMAILS", raising=False)
    monkeypatch.setenv("ADMIN_EMAILS", EMAIL)
    assert ApiSettings(_env_file=None).admin_emails == []


async def test_superadmin_access(platform):
    settings = platform.app.state.settings
    async with client(platform) as api:
        assert (await api.get(f"{ADMIN}/overview")).status_code == 401
        settings.admin_emails = [EMAIL]
        auth = await signup(api, EMAIL.upper())
        assert auth["is_admin"] is False
        assert (await api.get(f"{ADMIN}/overview")).status_code == 403
        async with platform.app.state.db.raw_session() as s:
            u = await s.scalar(select(User).where(User.email == EMAIL))
            u.email_verified_at = datetime.now(UTC)
        assert (await api.get(f"{AUTH}/me")).json()["is_admin"]
        assert (await api.get(f"{ADMIN}/overview")).status_code == 200
        await api.post(f"{AUTH}/logout")
        logged_in = await api.post(
            f"{AUTH}/login", json={"email": EMAIL, "password": "test-password"}
        )
        assert logged_in.json()["is_admin"]

        settings.admin_emails = []
        assert not (await api.get(f"{AUTH}/me")).json()["is_admin"]
        response = await api.get(f"{ADMIN}/overview")
        assert (response.status_code, response.json()["detail"]) == (
            403,
            "Super-admin access required",
        )
        async with platform.app.state.db.raw_session() as s:
            (await s.get(User, UUID(auth["user"]["id"]))).github_login = "GitHubOperator"
        settings.admin_logins = ["githuboperator"]
        assert (
            await api.get(
                f"{ADMIN}/overview",
                headers={"Authorization": "Bearer " + logged_in.json()["access_token"]},
            )
        ).status_code == 200

        # The explicit service token takes precedence even with an admin session cookie.
        service = {"Authorization": "Bearer test-token"}
        settings.admin_emails = ["service@repohive.local"]
        assert (await api.get(f"{ADMIN}/overview", headers=service)).status_code == 403
        assert not (await api.get(f"{AUTH}/me", headers=service)).json()["is_admin"]
        await api.post(f"{AUTH}/logout")
        settings.dev_auth, settings.api_bearer_token = True, None
        assert (await api.get(f"{ADMIN}/overview")).status_code == 403
        assert not (await api.get(f"{AUTH}/me")).json()["is_admin"]


async def test_github_login_allowlist(platform, monkeypatch):
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "oauth-app")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_SECRET", "test-secret")
    settings = ApiSettings(admin_logins="  gItHuBoPeRaToR ")
    platform.app.state.settings = settings

    def github(req):
        if req.url.path == "/login/oauth/access_token":
            return httpx.Response(200, json={"access_token": "fixture-token"})
        assert req.url.path == "/user"
        return httpx.Response(200, json={"login": "GitHubOperator", "email": EMAIL})

    async with (
        httpx.AsyncClient(
            base_url="https://api.github.com", transport=httpx.MockTransport(github)
        ) as gh,
        client(platform) as api,
    ):
        platform.app.state.github_http = gh
        redirect = await api.get(f"{AUTH}/github/start")
        state = parse_qs(urlparse(redirect.headers["location"]).query)["state"][0]
        callback = await api.get(
            f"{AUTH}/github/callback", params={"code": "test-code", "state": state}
        )
        assert callback.status_code == 302
        assert (await api.get(f"{AUTH}/me")).json()["is_admin"]
        assert (await api.get(f"{ADMIN}/overview")).status_code == 200


async def test_tenant_repo_and_instance_metrics(platform, admin):
    repo = await platform.register()
    tid = UUID(repo["tenant_id"])
    queued = (await platform.hook("issues", dict(EVENT, issue=ISSUE, action="opened"))).json()
    run_id = UUID(queued["run_id"])
    now = datetime.now(UTC)
    async with platform.app.state.db.tenant_session(tid) as s:
        tenant = await s.get(Tenant, tid)
        tenant.stripe_customer_id = "private-customer-id"
        old = AgentRun(
            tenant_id=tid,
            repo_id=UUID(repo["id"]),
            agent="fix",
            trigger="manual",
            workflow_id=str(uuid4()),
            base_sha=BASE,
            status=RunStatus.FAILED,
            started_at=now - timedelta(days=40),
            finished_at=now - timedelta(days=40, seconds=-5),
            report={"error": "x" * 500},
        )
        s.add(old)
        await UsageMeter(s).record(run_id, "runtime", sandbox_seconds=Decimal(90))
    instance = (await admin.get(f"{ADMIN}/overview")).json()
    assert instance["health"] == {"database": "ok", "temporal": "disabled"}
    assert (instance["total_tenants"], instance["active_tenants"], instance["total_users"]) == (
        2,
        2,
        1,
    )
    assert (instance["total_repos"], instance["enabled_repos"], instance["active_runs"]) == (
        1,
        1,
        1,
    )
    assert instance["runs_24h"] == instance["runs_30d"] == {"QUEUED": 1}
    assert instance["sandbox_minutes_month"] == 1.5

    found = (await admin.get(f"{ADMIN}/tenants", params={"q": EMAIL.upper()})).json()
    assert found["total"] == 1
    assert found["items"][0]["users"][0]["role"] == "owner"
    updated = (await admin.patch(f"{ADMIN}/tenants/{tid}", json={"plan": "TEAM"})).json()
    assert updated["plan"] == "TEAM" and updated["stripe_customer_id"] is True
    assert updated["repo_count"] == updated["enabled_repo_count"] == 1
    assert updated["runs_count"] == 2 and updated["runs_30d"] == 1
    assert updated["usage"] == {"sandbox_minutes_month": 1.5, "runs": 1}
    assert [r["id"] for r in updated["recent_runs"]] == [str(run_id), str(old.id)]
    assert updated["recent_runs"][0]["queued_at"]
    assert updated["recent_runs"][1]["duration_seconds"] == 5
    assert updated["recent_runs"][1]["summary"] == "x" * 300
    assert (await admin.get(f"{ADMIN}/tenants/{tid}")).json() == updated
    assert (await admin.get(f"{ADMIN}/tenants?plan=TEAM&status=active")).json()["total"] == 1
    assert (await admin.get(f"{ADMIN}/tenants?plan=TEAM&offset=1")).json() == {
        "items": [],
        "total": 1,
    }
    runs = (
        await admin.get(
            f"{ADMIN}/runs",
            params={
                "tenant_id": repo["tenant_id"],
                "agent": "fix",
                "status": "FAILED",
            },
        )
    ).json()
    assert runs["total"] == 1 and runs["items"] == updated["recent_runs"][1:]
    assert (await admin.post(f"{ADMIN}/runs/{old.id}/cancel")).status_code == 409

    for enabled in [False, True]:
        assert (await admin.patch(f"{ADMIN}/repos/{repo['id']}", json={"enabled": enabled})).json()[
            "enabled"
        ] is enabled
        assert (await platform.client.get("/api/v1/repos")).json()[0]["enabled"] is enabled
    logs = (await admin.get(f"{ADMIN}/audit-logs?actor=OPERATOR")).json()
    assert [row["action"] for row in logs["items"]] == [
        "repo.enable",
        "repo.disable",
        "tenant.plan_override",
    ]
    plan = logs["items"][-1]
    assert plan["actor_login"] == EMAIL and plan["actor_user_id"]
    assert (plan["target_type"], plan["target_id"]) == ("tenant", str(tid))
    assert plan["details_json"] == {"previous_plan": "FREE", "plan": "TEAM"}


async def test_contact_inbox(platform, admin):
    response = await platform.client.post(
        "/api/v1/public/contact",
        json={
            "name": "Support user",
            "email": "user@example.com",
            "message": "Help with workspace setup",
        },
    )
    contact_id = response.json()["id"]
    entries = (await admin.get(f"{ADMIN}/contacts?status=new&q=SETUP")).json()
    assert entries["total"] == 1
    assert entries["items"][0]["updated_at"] is None
    body = {"status": "in_progress", "admin_notes": "Investigating"}
    updated = (await admin.patch(f"{ADMIN}/contacts/{contact_id}", json=body)).json()
    assert updated["updated_at"] and updated["admin_notes"] == body["admin_notes"]
    assert (await admin.get(f"{ADMIN}/contacts?status=new")).json()["total"] == 0
    assert (await admin.get(f"{ADMIN}/contacts?q=Investi")).json()["items"] == [updated]
    assert (await admin.get(f"{ADMIN}/overview")).json()["contacts"] == {
        "new": 0,
        "in_progress": 1,
        "resolved": 0,
        "spam": 0,
        "open": 1,
    }
    log = (await admin.get(f"{ADMIN}/audit-logs?action=contact.update")).json()["items"][0]
    assert log["target_id"] == contact_id and log["details_json"] == body
    r = await admin.patch(
        f"{ADMIN}/contacts/{contact_id}", json={"admin_notes": None, "status": "resolved"}
    )
    assert r.json()["admin_notes"] is None
    assert (await admin.get(f"{ADMIN}/overview")).json()["contacts"]["open"] == 0
    assert (
        await admin.patch(f"{ADMIN}/contacts/{contact_id}", json={"status": "bogus"})
    ).status_code == 422


async def test_suspend_enforcement_and_restore(platform, admin):
    repo = await platform.register()
    tid = UUID(repo["tenant_id"])
    event = dict(EVENT, issue=ISSUE, action="opened")
    active = (await platform.hook("issues", event)).json()["run_id"]
    temporal = Mock()
    temporal.get_workflow_handle.return_value.cancel = AsyncMock(
        side_effect=RPCError("Temporal down", RPCStatusCode.UNAVAILABLE, b"")
    )
    platform.app.state.temporal = temporal
    updated = await admin.patch(
        f"{ADMIN}/tenants/{tid}",
        json={
            "suspended": True,
            "suspended_reason": "Support review",
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["suspended_at"]
    run = updated.json()["recent_runs"][0]
    assert run["id"] == active and run["status"] == "CANCELED" and run["finished_at"]
    temporal.get_workflow_handle.return_value.cancel.assert_awaited_once()
    platform.app.state.temporal = None
    assert (await platform.hook("issues", event)).json()["detail"] == "Tenant suspended"
    async with platform.app.state.db.tenant_session(tid) as s:
        with pytest.raises(PermissionError, match="Tenant suspended"):
            await admit_run(s, UUID(active), byok=True)
    assert (await platform.client.get("/api/v1/repos")).status_code == 200
    me = (await platform.client.get(f"{AUTH}/me")).json()["tenant"]
    assert me["suspended"] and me["suspended_reason"] == "Support review"
    for method, path in [
        ("POST", "runs"),
        ("PATCH", "plans/" + str(uuid4())),
        ("DELETE", "plans/" + str(uuid4())),
        ("PUT", "settings/runtime"),
    ]:
        r = await platform.client.request(method, "/api/v1/" + path, json={})
        assert (r.status_code, r.json()["detail"]) == (403, "Workspace suspended")
    assert (await admin.get(f"{ADMIN}/tenants?status=suspended")).json()["total"] == 1
    result = (await admin.patch(f"{ADMIN}/tenants/{tid}", json={"suspended": False})).json()
    assert not result["suspended"] and result["suspended_reason"] is None
    restored = (await platform.hook("issues", event)).json()
    assert restored["status"] == "queued"
    async with platform.app.state.db.tenant_session(tid) as s:
        assert (await admit_run(s, UUID(restored["run_id"]), byok=True)).status == RunStatus.RUNNING
    actions = [a["action"] for a in (await admin.get(f"{ADMIN}/audit-logs")).json()["items"]]
    assert actions == ["tenant.unsuspend", "run.cancel", "tenant.suspend"]

    # An administrator's own suspension still allows auth and admin operations.
    own_tid = (await admin.get(f"{AUTH}/me")).json()["tenant"]["id"]
    await admin.patch(f"{ADMIN}/tenants/{own_tid}", json={"suspended": True})
    assert (await admin.put("/api/v1/settings/runtime", json={})).status_code == 403
    assert (await admin.get(f"{AUTH}/me")).json()["tenant"]["suspended"]
    assert (
        await admin.patch(f"{ADMIN}/tenants/{own_tid}", json={"plan": "TEAM"})
    ).status_code == 200
    assert (await admin.post(f"{AUTH}/logout")).status_code == 200


async def test_cancel_and_recover_pending_run(platform, admin, monkeypatch):
    repo = await platform.register()
    start = AsyncMock(side_effect=ConnectionError())
    monkeypatch.setattr(platform.starter, "start", start)
    data = {"repo_id": repo["id"], "agent": "triage", "number": 3, "request": "Check tests"}
    response = await platform.client.post("/api/v1/runs", json=data)
    assert response.status_code == 201, response.text
    run = response.json()
    temporal = Mock()
    temporal.get_workflow_handle.return_value.cancel = AsyncMock(
        side_effect=RPCError("Not started", RPCStatusCode.NOT_FOUND, b"")
    )
    platform.app.state.temporal = temporal
    r = await admin.post(f"{ADMIN}/runs/{run['id']}/cancel")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "CANCELED" and r.json()["finished_at"]
    temporal.get_workflow_handle.assert_called_once_with(run["workflow_id"])
    temporal.get_workflow_handle.return_value.cancel.assert_awaited_once()
    assert (await admin.post(f"{ADMIN}/runs/{run['id']}/cancel")).status_code == 409
    entries = (await admin.get(f"{ADMIN}/audit-logs?action=run.cancel")).json()
    assert entries["total"] == 1 and entries["items"][0]["target_id"] == run["id"]
    tid = UUID(repo["tenant_id"])
    stmt = select(RunStep).where(
        RunStep.run_id == UUID(run["id"]), RunStep.seq == JournalSeq.DISPATCH
    )
    async with platform.app.state.db.tenant_session(tid) as s:
        step = await s.scalar(stmt)
        assert step.output["canceled"]
        step.output = null()  # Older cancellation paths can leave the dispatch pending.
    start.reset_mock()
    await dispatch_pending(platform.app)
    start.assert_not_awaited()
    async with platform.app.state.db.tenant_session(tid) as s:
        assert (await s.scalar(stmt)).output["canceled"]


async def test_admin_not_found(admin):
    missing = uuid4()
    for method, path, body in [
        ("GET", f"tenants/{missing}", None),
        ("PATCH", f"tenants/{missing}", {"suspended": True}),
        ("PATCH", f"repos/{missing}", {"enabled": False}),
        ("PATCH", f"contacts/{missing}", {"status": "spam"}),
        ("POST", f"runs/{missing}/cancel", None),
    ]:
        assert (await admin.request(method, f"{ADMIN}/{path}", json=body)).status_code == 404


@pytest.mark.skipif(
    not os.getenv("TEST_POSTGRES_URL"), reason="Requires migrated FORCE RLS database"
)
async def test_admin_discovers_tenants_under_force_rls():
    db = Database(os.environ["TEST_POSTGRES_URL"])
    default_tid = uuid4()
    email = f"operator-{uuid4()}@example.org"
    settings = ApiSettings(
        database_url=os.environ["TEST_POSTGRES_URL"],
        default_tenant_id=default_tid,
        temporal_host=None,
        admin_emails=[email],
        seed_demo_data=False,
    )
    app = create_app(settings, ApiDependencies(database=db))
    users = []
    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                base_url="http://test", transport=httpx.ASGITransport(app=app)
            ) as api,
        ):
            admin_auth = await signup(api, email)
            users.append(admin_auth)
            other_auth = await signup(api, f"owner-{uuid4()}@example.org")
            users.append(other_auth)
            api.headers["Authorization"] = "Bearer " + admin_auth["access_token"]
            async with db.raw_session() as s:
                assert (await s.scalars(select(Tenant.id))).all() == []
            for tid in (default_tid, admin_auth["tenant"]["id"], other_auth["tenant"]["id"]):
                page = (await api.get(f"{ADMIN}/tenants", params={"q": str(tid)})).json()
                assert page["total"] == 1 and page["items"][0]["id"] == str(tid)
            other = other_auth["tenant"]["id"]
            updated = await api.patch(
                f"{ADMIN}/tenants/{other}", json={"plan": "TEAM", "suspended": True}
            )
            assert updated.status_code == 200, updated.text
            assert updated.json()["users"][0]["id"] == other_auth["user"]["id"]
            api.headers["Authorization"] = "Bearer " + other_auth["access_token"]
            me = (await api.get(f"{AUTH}/me")).json()
            assert me["tenant"]["suspended"] and me["tenant"]["plan"] == "TEAM"
            assert not me["is_admin"]
    finally:
        for auth in users:
            tid = UUID(auth["tenant"]["id"])
            uid = UUID(auth["user"]["id"])
            async with db.tenant_session(tid) as s:
                await s.execute(delete(AdminAuditLog).where(AdminAuditLog.actor_user_id == uid))
                for model in (UserSession, TenantMembership, WorkspaceSettings):
                    await s.execute(delete(model).where(model.tenant_id == tid))
                await s.execute(delete(User).where(User.id == uid))
                await s.execute(delete(Tenant).where(Tenant.id == tid))
        async with db.tenant_session(default_tid) as s:
            await s.execute(delete(Tenant).where(Tenant.id == default_tid))
        await db.engine.dispose()
