import hashlib
import hmac
import json
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
from conftest import BASE
from repohive_api.app import create_app
from repohive_api.settings import ApiSettings
from repohive_billing import UsageMeter
from repohive_db import Tenant


async def test_health_auth_and_tenant_scope(platform):
    api = platform.client
    assert (await api.get("/api/v1/health")).json() == {
        "database": "ok",
        "status": "ok",
        "version": "0.1.0",
    }
    assert (
        await api.get("/api/v1/repos", headers={"Authorization": "Bearer wrong"})
    ).status_code == 401
    repo = await platform.register()
    foreign = uuid4()
    async with platform.app.state.db.tenant_session(foreign) as s:
        s.add(Tenant(id=foreign, slug="other"))
    assert (await api.get("/api/v1/repos", headers={"X-Tenant-ID": str(foreign)})).json() == [repo]
    assert (await api.get(f"/api/v1/repos/{uuid4()}/policy")).status_code == 404


async def test_manual_runs_and_snapshots(platform):
    api = platform.client
    repo = await platform.register()
    url = f"/api/v1/repos/{repo['id']}/policy"
    assert (await api.get(url)).json()["version"] == 1
    assert (await api.put(url, json={"unknown": 1})).status_code == 422
    saved = (await api.put(url, json={"maxFilesChanged": 2})).json()
    assert (await api.get(url)).json() == saved and saved["maxFilesChanged"] == 2
    body = {"repo_id": repo["id"], "agent": "triage", "base_sha": BASE, "number": 3}
    assert (await api.post("/api/v1/runs", json=body | {"base_sha": "b" * 40})).status_code == 409
    run = (await api.post("/api/v1/runs", json=body)).json()
    assert run["workflow_id"] in platform.starter.runs
    path = "/api/v1/runs/" + run["id"]
    assert (await api.get(path)).json() == run
    assert (await api.get(path + "/steps")).json()[0]["output"] == {"started": True}
    for params in [{"agent": "fix"}, {"status": "DONE"}, {"offset": 1}, {"repo_id": str(uuid4())}]:
        assert (await api.get("/api/v1/runs", params=params)).json() == []
    assert (
        await api.get(
            "/api/v1/runs", params={"limit": 1, "status": "QUEUED", "repo_id": repo["id"]}
        )
    ).json() == [run]
    assert (await api.get("/api/v1/runs", params={"limit": 0})).status_code == 422
    assert (await api.get(f"/api/v1/runs/{uuid4()}/steps")).status_code == 404
    assert (await api.post("/api/v1/runs", json=body | {"agent": "plan"})).status_code == 403


async def test_plans_and_usage(platform):
    api = platform.client
    repo = await platform.register()
    fields = dict(
        repo_id=repo["id"],
        issue_number=3,
        position=1,
        title="Repair",
        key="repair",
        file_scope=["src/**"],
    )
    response = await api.post("/api/v1/plans", json=fields)
    assert response.status_code == 201
    item = response.json()
    assert (await api.post("/api/v1/plans", json=fields)).status_code == 409
    path = f"/api/v1/plans/{item['id']}"
    assert (await api.patch(path, json={"status": "approved", "title": "Fix"})).json()[
        "status"
    ] == "approved"
    assert (await api.get("/api/v1/plans")).json()[0]["title"] == "Fix"
    run = (await api.post("/api/v1/runs", json=dict(repo_id=repo["id"], agent="triage"))).json()
    async with platform.app.state.db.tenant_session(UUID(repo["tenant_id"])) as s:
        await UsageMeter(s).record(
            UUID(run["id"]),
            "test",
            sandbox_seconds=Decimal(90),
            prompt_tokens=12,
            completion_tokens=3,
            cost_usd=Decimal(".014"),
        )
    usage = (await api.get("/api/v1/usage")).json()
    assert Decimal(usage["sandbox_minutes"]) == Decimal("1.5")
    assert (usage["tokens_in"], usage["tokens_out"], Decimal(usage["cost_usd"])) == (
        12,
        3,
        Decimal(".014"),
    )
    assert usage["limits"]["concurrency"] == 1


async def test_checkout_rejects_unavailable_and_client_supplied_prices(platform, monkeypatch):
    api = platform.client
    billing = platform.app.state.billing
    customers, sessions = AsyncMock(), AsyncMock()
    monkeypatch.setattr(billing.client.v1.customers, "create_async", customers)
    monkeypatch.setattr(billing.client.v1.checkout.sessions, "create_async", sessions)
    url = "/api/v1/billing/checkout"
    monkeypatch.setattr(billing, "prices", {"TEAM": "price_team"})
    for plan in ("FREE", "PRO", "ENTERPRISE"):
        assert (await api.post(url, json={"plan": plan})).status_code == 422
    for field in ("price", "amount", "currency", "offer", "country", "tenant_id"):
        response = await api.post(url, json={"plan": "TEAM", field: "untrusted"})
        assert response.status_code == 422
    for prices in (
        {"TEAM": ""},
        {"TEAM": "   "},
        {"TEAM": " price_team"},
        {"TEAM": "price_team", "PRO": "price_team"},
        {"TEAM": "price_team", "PRO": "price_team "},
    ):
        monkeypatch.setattr(billing, "prices", prices)
        response = await api.post(url, json={"plan": "TEAM"})
        assert response.status_code == 503
        assert "price_team" not in response.text
    customers.assert_not_awaited()
    sessions.assert_not_awaited()


async def test_existing_subscription_requires_portal(platform, monkeypatch):
    state = platform.app.state
    tenant_id = state.settings.default_tenant_id
    async with state.db.tenant_session(tenant_id) as session:
        tenant = await session.get(Tenant, tenant_id)
        tenant.stripe_customer_id = "cus_current"
        tenant.stripe_subscription_id = "sub_current"
    monkeypatch.setattr(state.billing, "prices", {"TEAM": "price_team"})
    create = AsyncMock()
    monkeypatch.setattr(state.billing.client.v1.checkout.sessions, "create_async", create)
    response = await platform.client.post("/api/v1/billing/checkout", json={"plan": "TEAM"})
    assert response.status_code == 422
    assert "portal" in response.json()["detail"]
    create.assert_not_awaited()


async def test_billing_routes(platform, monkeypatch):
    api = platform.client
    plans = (await api.get("/api/v1/billing/plans")).json()
    assert "build" in plans["TEAM"]["agents"] and not plans["FREE"]["private_repositories"]
    billing = platform.app.state.billing
    assert (await api.post("/api/v1/billing/checkout", json={"plan": "FREE"})).status_code == 422
    monkeypatch.setattr(billing, "prices", {"TEAM": "price_team", "PRO": "price_pro"})
    monkeypatch.setattr(
        billing.client.v1.customers,
        "create_async",
        AsyncMock(return_value=SimpleNamespace(id="cus")),
    )
    create = AsyncMock(return_value=SimpleNamespace(url="https://checkout.example", id="session"))
    monkeypatch.setattr(billing.client.v1.checkout.sessions, "create_async", create)
    request_id = uuid4()
    response = await api.post(
        "/api/v1/billing/checkout?country=US&offer=ignored",
        json={"plan": "TEAM", "request_id": str(request_id)},
    )
    assert response.json()["session_id"] == "session"
    create.assert_awaited_once()
    params = create.await_args.args[0]
    tenant_id = str(platform.app.state.settings.default_tenant_id)
    assert params["line_items"] == [{"price": "price_team", "quantity": 1}]
    assert params["client_reference_id"] == tenant_id
    assert params["subscription_data"] == {"metadata": {"tenant_id": tenant_id}}
    assert params["mode"] == "subscription"
    assert params["success_url"] == billing.dashboard_url + "/billing?checkout=success"
    assert params["cancel_url"] == billing.dashboard_url + "/billing"
    assert create.await_args.kwargs["options"] == {
        "idempotency_key": f"checkout/{tenant_id}/{request_id}"
    }
    monkeypatch.setattr(
        billing.client.v1.billing_portal.sessions,
        "create_async",
        AsyncMock(return_value=SimpleNamespace(url="https://portal.example")),
    )
    assert (await api.post("/api/v1/billing/portal")).json()["url"] == "https://portal.example"
    portal = billing.client.v1.billing_portal.sessions.create_async
    portal.assert_awaited_once_with(
        {"customer": "cus", "return_url": billing.dashboard_url + "/billing"}
    )
    body = b'{"id":"evt","object":"event","type":"irrelevant","data":{"object":{}}}'
    assert (await api.post("/api/v1/billing/webhook", content=body)).status_code == 400
    now = str(int(time.time()))
    sig = hmac.new(b"stripe-secret", now.encode() + b"." + body, hashlib.sha256).hexdigest()
    api.headers.clear()
    assert (
        await api.post(
            "/api/v1/billing/webhook",
            content=body,
            headers={"Stripe-Signature": f"t={now},v1={sig}"},
        )
    ).status_code == 200


async def test_self_hosted_billing_and_dev_dispatcher():
    app = create_app(
        ApiSettings(
            database_url="sqlite+aiosqlite:///:memory:",
            dev_auth=True,
            temporal_host=None,
            self_hosted=True,
        )
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as api,
    ):
        for path, data in [("checkout", {"plan": "TEAM"}), ("portal", {})]:
            result = (await api.post("/api/v1/billing/" + path, json=data)).json()
            assert result["self_hosted"] and result["url"] is None
        assert (await api.get("/api/v1/usage")).json()["limits"] is None


def test_openapi_export_matches_application():
    expected = Path(__file__).resolve().parents[1] / "packages/contracts/openapi.json"
    assert json.loads(expected.read_text()) == create_app().openapi()


async def test_plan_dependencies_and_delete(platform):
    repo = await platform.register()
    api = platform.client
    fields = dict(
        repo_id=repo["id"],
        issue_number=8,
        position=0,
        title="Prepare",
        key="a",
        file_scope=["src/**"],
    )
    a = (await api.post("/api/v1/plans", json=fields)).json()["id"]
    b = (
        await api.post("/api/v1/plans", json=dict(fields, position=1, key="b", depends_on=["a"]))
    ).json()["id"]
    assert (await api.patch(f"/api/v1/plans/{a}", json={"depends_on": ["b"]})).status_code == 409
    assert (await api.delete(f"/api/v1/plans/{a}")).status_code == 409
    assert (await api.delete(f"/api/v1/plans/{b}")).status_code == 204
    assert (await api.delete(f"/api/v1/plans/{a}")).status_code == 204


async def test_manual_queue_survives_dispatch_outage(platform, monkeypatch):
    from repohive_api.app import dispatch_pending

    repo = await platform.register()
    with monkeypatch.context() as patch:
        patch.setattr(platform.starter, "start", AsyncMock(side_effect=TimeoutError))
        response = await platform.client.post(
            "/api/v1/runs", json={"repo_id": repo["id"], "agent": "triage"}
        )
    assert response.status_code == 201 and not platform.starter.runs
    run = response.json()
    assert run["status"] == "QUEUED"
    await dispatch_pending(platform.app)
    assert platform.starter.runs[run["workflow_id"]].run_id == UUID(run["id"])
