from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
from repohive_api.app import create_app
from repohive_api.runtime import ApiDependencies, MemoryStarter
from repohive_api.settings import ApiSettings
from repohive_billing import FeatureKey
from repohive_db import TenantEntitlementOverride


def _stub_github_rollback(app, receipt):
    """Serve the seeded receipt's PR and branch from an in-memory GitHub."""
    branch = receipt["branch_name"]
    number = receipt["pr_number"]
    state = {"pr": "open", "branch": True}

    class _Access:
        prefix = "/repos/stub"

        async def headers(self, **permissions):
            return {}

        class client:  # noqa: N801
            @staticmethod
            async def request(method, url, json=None, headers=None):
                if method == "GET" and url.endswith(f"/pulls/{number}"):
                    return httpx.Response(
                        200,
                        json={
                            "number": number,
                            "state": state["pr"],
                            "merged": False,
                            "html_url": f"https://github.com/stub/pull/{number}",
                            "base": {"ref": "main"},
                            "head": {"ref": branch},
                        },
                    )
                if method == "PATCH" and url.endswith(f"/pulls/{number}"):
                    state["pr"] = json["state"]
                    return httpx.Response(200, json={"state": state["pr"]})
                if method == "DELETE" and "/git/refs/heads/" in url:
                    if not state["branch"]:
                        return httpx.Response(422, json={"message": "Reference does not exist"})
                    state["branch"] = False
                    return httpx.Response(204)
                return httpx.Response(404, json={"message": "Not Found"})

    app.state.access = lambda installation, repo: _Access()


async def _make_app(tmp_path, *, env: str = "development", self_hosted: bool = False):
    starter = MemoryStarter()
    return create_app(
        ApiSettings(
            database_url=f"sqlite+aiosqlite:///{tmp_path}/cp.db",
            temporal_host=None,
            dashboard_url="http://localhost:3000",
            api_public_url="http://localhost:8000",
            self_hosted=self_hosted,
            repohive_env=env,
            enable_dev_endpoints=(env != "production"),
            repohive_secret_key="test-strong-secret-key-for-entitlements-32-chars-min",
            seed_demo_data=True,
        ),
        ApiDependencies(workflow_starter=starter),
    )


async def test_paywall_enforcement_beta_flags_and_dev_plan_switcher(tmp_path):
    app = await _make_app(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as client,
    ):
        signup = await client.post(
            "/api/v1/auth/signup",
            json={
                "email": "founder@repohive.dev",
                "password": "password1234",
                "name": "Tushar",
                "workspace_name": "Acme",
            },
        )
        assert signup.status_code == 201, signup.text
        tid = UUID(signup.json()["tenant"]["id"])

        # Starts on FREE plan
        ent = await client.get("/api/v1/entitlements")
        assert ent.status_code == 200
        edata = ent.json()
        assert edata["plan"] == "FREE"
        assert edata["dev_plan_switch_enabled"] is True
        assert edata["features"][FeatureKey.AGENT_TRIAGE.value]["allowed"] is True
        assert edata["features"][FeatureKey.OPS_ROLLBACK_PR.value]["allowed"] is False
        assert edata["features"][FeatureKey.OPS_KILL_SWITCH.value]["allowed"] is False
        assert edata["features"][FeatureKey.OPS_APPROVAL_GATES.value]["allowed"] is False

        # Seeded operational records exist
        receipts = (await client.get("/api/v1/rollbacks")).json()
        assert len(receipts) >= 2
        webhooks = (await client.get("/api/v1/logs/webhooks")).json()
        assert len(webhooks) >= 2
        approvals = (await client.get("/api/v1/approvals")).json()
        assert len(approvals) >= 1

        # FREE plan gets 402 Payment Required on Pro/Team/Enterprise features
        rb_free = await client.post(
            f"/api/v1/rollbacks/{receipts[0]['id']}/execute",
            json={"reason": "test"},
        )
        assert rb_free.status_code == 402
        detail = rb_free.json()["detail"]
        assert detail["code"] == "feature_locked"
        assert detail["feature"] == FeatureKey.OPS_ROLLBACK_PR.value
        assert detail["required_plan"] == "PRO"
        assert detail["upgrade_url"] == "/dashboard/billing"

        assert (await client.get("/api/v1/logs/stream")).status_code == 402
        assert (
            await client.post(f"/api/v1/logs/webhooks/{webhooks[0]['delivery_id']}/replay")
        ).status_code == 402
        assert (
            await client.post("/api/v1/controls/kill-switch", json={"active": True})
        ).status_code == 402
        assert (await client.get("/api/v1/logs/audit")).status_code == 402

        # Beta toggle ineligible on FREE
        beta_free = await client.post(
            f"/api/v1/entitlements/beta/{FeatureKey.OPS_SCHEDULED_RUNS.value}",
            json={"enabled": True},
        )
        assert beta_free.status_code == 402

        # Switch to PRO -> unlocks live logs, webhook replay, rollbacks; Team features still 402
        sw_pro = await client.post("/api/v1/billing/dev-switch-plan", json={"plan": "PRO"})
        assert sw_pro.status_code == 200
        assert sw_pro.json()["plan"] == "PRO"
        assert sw_pro.json()["features"][FeatureKey.OPS_ROLLBACK_PR.value]["allowed"] is True
        assert sw_pro.json()["features"][FeatureKey.OPS_KILL_SWITCH.value]["allowed"] is False

        stream_resp = await client.get("/api/v1/logs/stream?once=1")
        assert stream_resp.status_code == 200
        assert "text/event-stream" in stream_resp.headers["content-type"]
        assert "event: log" in stream_resp.text

        replay = await client.post(f"/api/v1/logs/webhooks/{webhooks[0]['delivery_id']}/replay")
        assert replay.status_code == 200
        assert replay.json()["replayed_count"] == 1
        assert replay.json()["status"] == "replayed"

        # 1-Click Rollback succeeds on PRO, double-rollback returns 409
        opened = next(r for r in receipts if r["action_type"] == "pr_opened")
        _stub_github_rollback(app, opened)
        rb_ok = await client.post(
            f"/api/v1/rollbacks/{opened['id']}/execute",
            json={"reason": "Regression found in smoke test"},
        )
        assert rb_ok.status_code == 200
        assert rb_ok.json()["status"] == "rolled_back"
        assert rb_ok.json()["rollback_pr_url"].startswith("https://github.com/")

        rb_dup = await client.post(
            f"/api/v1/rollbacks/{opened['id']}/execute",
            json={"reason": "Retry"},
        )
        assert rb_dup.status_code == 409

        # Approval decisions are a safety control and are not paywalled, even on PRO
        assert sw_pro.json()["features"][FeatureKey.OPS_APPROVAL_GATES.value]["allowed"] is False

        # Switch to TEAM -> unlocks approvals, kill switch, audit log, and beta opt-in
        sw_team = await client.post("/api/v1/billing/dev-switch-plan", json={"plan": "TEAM"})
        assert sw_team.status_code == 200
        assert sw_team.json()["features"][FeatureKey.OPS_APPROVAL_GATES.value]["allowed"] is True
        assert sw_team.json()["features"][FeatureKey.OPS_KILL_SWITCH.value]["allowed"] is True
        assert (
            sw_team.json()["features"][FeatureKey.OPS_SCHEDULED_RUNS.value]["beta_eligible"] is True
        )
        assert sw_team.json()["features"][FeatureKey.OPS_SCHEDULED_RUNS.value]["allowed"] is False

        # Toggle Beta ON -> unlocks ops.scheduled_runs with source == "beta"
        beta_on = await client.post(
            f"/api/v1/entitlements/beta/{FeatureKey.OPS_SCHEDULED_RUNS.value}",
            json={"enabled": True},
        )
        assert beta_on.status_code == 200
        assert beta_on.json()["allowed"] is True
        assert beta_on.json()["source"] == "beta"
        assert beta_on.json()["beta_enabled"] is True

        # Approve pending run
        app_ok = await client.post(
            f"/api/v1/approvals/{approvals[0]['run_id']}/decision",
            json={"decision": "approve", "note": "Looks clean"},
        )
        assert app_ok.status_code == 200
        assert app_ok.json()["decision"] == "approved"
        assert app_ok.json()["status"] == "DONE"

        # Engage & Release Global Kill Switch
        ks_on = await client.post(
            "/api/v1/controls/kill-switch",
            json={"active": True, "reason": "Incident #99"},
        )
        assert ks_on.status_code == 200
        assert ks_on.json()["active"] is True
        assert ks_on.json()["reason"] == "Incident #99"

        ks_off = await client.post("/api/v1/controls/kill-switch", json={"active": False})
        assert ks_off.status_code == 200
        assert ks_off.json()["active"] is False

        # Audit log works on TEAM, export still 402 until ENTERPRISE
        audit = await client.get("/api/v1/logs/audit")
        assert audit.status_code == 200
        actions = {row["action"] for row in audit.json()}
        assert "rollback.executed" in actions
        assert "approval.approved" in actions
        assert "controls.kill_switch_engaged" in actions
        assert "beta.toggled" in actions

        assert (await client.get("/api/v1/logs/audit/export?format=csv")).status_code == 402

        # Per-tenant override unlocks audit export even before Enterprise
        async with app.state.db.tenant_session(tid) as s:
            s.add(
                TenantEntitlementOverride(
                    tenant_id=tid,
                    feature_key=FeatureKey.GOV_AUDIT_EXPORT.value,
                    allowed=True,
                    reason="Compliance trial",
                    expires_at=datetime.now(UTC) + timedelta(days=7),
                )
            )
        exp_csv = await client.get("/api/v1/logs/audit/export?format=csv")
        assert exp_csv.status_code == 200
        assert "text/csv" in exp_csv.headers["content-type"]
        assert "rollback.executed" in exp_csv.text


async def test_repo_pause_resume_and_policy_snapshot_restore(tmp_path):
    app = await _make_app(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as client,
    ):
        await client.post(
            "/api/v1/auth/signup",
            json={"email": "ops@repohive.dev", "password": "password1234", "name": "Ops"},
        )
        repos = (await client.get("/api/v1/repos")).json()
        assert len(repos) >= 1
        repo_id = next(r["id"] for r in repos if r["full_name"] == "imTusharsingh/repohive")

        paused = await client.post(
            f"/api/v1/repos/{repo_id}/pause",
            json={"reason": "Release freeze"},
        )
        assert paused.status_code == 200
        assert paused.json()["paused"] is True
        assert paused.json()["paused_reason"] == "Release freeze"

        resumed = await client.post(f"/api/v1/repos/{repo_id}/resume")
        assert resumed.status_code == 200
        assert resumed.json()["paused"] is False

        history = (await client.get(f"/api/v1/repos/{repo_id}/policy/history")).json()
        assert len(history) == 2
        v1 = next(h for h in history if h["version"] == 1)

        restored = await client.post(f"/api/v1/repos/{repo_id}/policy/restore/{v1['id']}")
        assert restored.status_code == 200
        assert restored.json()["version"] == 3
        assert "Restored from policy v1" in restored.json()["note"]


async def test_dev_plan_switch_blocked_in_production(tmp_path):
    app = await _make_app(tmp_path, env="production")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as client,
    ):
        await client.post(
            "/api/v1/auth/signup",
            json={"email": "prod@repohive.dev", "password": "password1234", "name": "Prod"},
        )
        resp = await client.post("/api/v1/billing/dev-switch-plan", json={"plan": "ENTERPRISE"})
        assert resp.status_code == 403


async def test_cloud_free_can_decide_held_approvals(tmp_path):
    app = await _make_app(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as client,
    ):
        signup = await client.post(
            "/api/v1/auth/signup",
            json={"email": "free@repohive.dev", "password": "password1234", "name": "Free"},
        )
        assert signup.status_code == 201, signup.text
        ent = (await client.get("/api/v1/entitlements")).json()
        assert ent["plan"] == "FREE"
        approvals = (await client.get("/api/v1/approvals")).json()
        pending = [a for a in approvals if a["decision"] == "pending"]
        assert pending
        decided = await client.post(
            f"/api/v1/approvals/{pending[0]['run_id']}/decision",
            json={"decision": "reject", "note": "Not now"},
        )
        assert decided.status_code == 200, decided.text
        assert decided.json()["decision"] == "rejected"


async def test_self_hosted_community_unlocks_every_ga_feature(tmp_path, monkeypatch):
    monkeypatch.delenv("REPOHIVE_LICENSE_TIER", raising=False)
    app = await _make_app(tmp_path, self_hosted=True)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as client,
    ):
        signup = await client.post(
            "/api/v1/auth/signup",
            json={"email": "selfhost@repohive.dev", "password": "password1234", "name": "Self"},
        )
        assert signup.status_code == 201, signup.text
        ent = (await client.get("/api/v1/entitlements")).json()
        assert ent["self_hosted"] is True
        for key, feat in ent["features"].items():
            if feat["stage"] == "ga":
                assert feat["allowed"] is True, key
        assert ent["features"][FeatureKey.OPS_APPROVAL_GATES.value]["allowed"] is True
        assert ent["features"][FeatureKey.AGENT_PLAN_BUILD.value]["allowed"] is True
        assert ent["features"][FeatureKey.OPS_KILL_SWITCH.value]["allowed"] is True
        assert ent["features"][FeatureKey.GOV_AUDIT_LOG.value]["allowed"] is True
        # Beta features stay opt-in unless the self-hosted license tier is enterprise.
        assert ent["features"][FeatureKey.OPS_SCHEDULED_RUNS.value]["allowed"] is False

        approvals = (await client.get("/api/v1/approvals")).json()
        pending = [a for a in approvals if a["decision"] == "pending"]
        assert pending
        decided = await client.post(
            f"/api/v1/approvals/{pending[0]['run_id']}/decision",
            json={"decision": "approve", "note": "Ship it"},
        )
        assert decided.status_code == 200, decided.text
        assert decided.json()["decision"] == "approved"
