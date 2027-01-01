"""Regression tests for the 2027-01-01 RepoHive core bulk-fix batch."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
from repohive_agents.orchestrator import is_substantive_patch
from repohive_api.app import create_app
from repohive_api.repo_health import detect_repo_stack
from repohive_api.security import hash_session_token
from repohive_api.settings import ApiSettings
from repohive_db import (
    EmailVerificationToken,
    PlanBoard,
    PlanItem,
    Repository,
)
from repohive_llm.router import compact_messages, default_run_token_budget


async def _make_app(tmp_path):
    return create_app(
        ApiSettings(
            database_url=f"sqlite+aiosqlite:///{tmp_path}/bulkfix.db",
            temporal_host=None,
            dev_auth=False,
            repohive_env="development",
            repohive_secret_key="test-secret-key-at-least-32-chars-long!",
            auth_cookie_domain=".example.test",
            dashboard_url="https://platform.example.test",
            seed_demo_data=False,
        )
    )


async def test_email_verification_and_duplicate_cookies(tmp_path):
    app = await _make_app(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as client,
    ):
        signup = await client.post(
            "/api/v1/auth/signup",
            json={"email": "verify@example.test", "password": "strong-password-1", "name": "Verify User"},
        )
        assert signup.status_code == 201, signup.text
        body = signup.json()
        assert body["user"]["email_verified"] is False
        token = body["access_token"]

        # Duplicate cookies should still authenticate and self-heal
        sess = await client.get(
            "/api/v1/auth/session",
            headers={"Cookie": f"repohive_session=rs_{'0' * 32}_{'a' * 43}; repohive_session={token}"},
        )
        assert sess.status_code == 200

        # Resend verification works while unverified
        resend = await client.post(
            "/api/v1/auth/resend-verification",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resend.status_code == 200
        assert resend.json()["status"] == "sent"

        # Insert a known verification token and verify it
        raw_evf = "evf_test_verification_token_123456"
        async with app.state.db.raw_session() as raw:
            uid = UUID(body["user"]["id"])
            raw.add(
                EmailVerificationToken(
                    user_id=uid,
                    token_hash=hash_session_token(raw_evf),
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                )
            )
            await raw.flush()

        ver = await client.post("/api/v1/auth/verify-email", json={"token": raw_evf})
        assert ver.status_code == 200
        assert ver.json()["status"] == "verified"

        me = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert me.status_code == 200
        assert me.json()["user"]["email_verified"] is True

        # Resend after verified returns already_verified
        resend2 = await client.post(
            "/api/v1/auth/resend-verification",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resend2.status_code == 200
        assert resend2.json()["status"] == "already_verified"

        # Logout clears both domain and host-only cookies
        out = await client.post("/api/v1/auth/logout", headers={"Cookie": f"repohive_session={token}"})
        assert out.status_code == 200
        set_cookies = out.headers.get_list("set-cookie")
        assert len(set_cookies) >= 2


async def test_llm_byok_status_and_delete(platform):
    api = platform.client
    put = await api.put(
        "/api/v1/settings/llm",
        json={
            "default_model": "openai/gpt-4o-mini",
            "openai_api_key": "sk-test-openai-key-9876",
            "run_token_budget": 250000,
        },
    )
    assert put.status_code == 200, put.text
    data = put.json()
    assert data["default_model_provider"] == "openai"
    assert data["default_model_is_small"] is True
    assert data["default_model_warning"]
    assert data["run_token_budget"] == 250000
    openai_prov = next(p for p in data["providers"] if p["provider"] == "openai")
    assert openai_prov["status"] == "saved"
    assert openai_prov["last4"] == "9876"

    platform.app.state.llm_test_completion = AsyncMock(return_value={"ok": True})
    test_res = await api.post("/api/v1/settings/llm/test", json={"provider": "openai"})
    assert test_res.status_code == 200
    assert test_res.json()["ok"] is True
    assert test_res.json()["verified_at"] is not None

    settings_after = (await api.get("/api/v1/settings")).json()
    openai_after = next(p for p in settings_after["providers"] if p["provider"] == "openai")
    assert openai_after["status"] == "verified"

    deleted = await api.delete("/api/v1/settings/llm/openai")
    assert deleted.status_code == 200
    openai_del = next(p for p in deleted.json()["providers"] if p["provider"] == "openai")
    assert openai_del["status"] == "not_set"
    assert openai_del["configured"] is False


async def test_stack_detect_node_no_deps():
    class FakeAccess:
        async def get(self, path, params=None, **kw):
            if path == "/contents":
                return [{"name": "package.json"}, {"name": "build.mjs"}, {"name": "README.md"}]
            if path == "/contents/package.json":
                pkg = {
                    "name": "tile-tangle-bot",
                    "scripts": {"build": "node build.mjs", "test": "node test.mjs"},
                }
                return {
                    "encoding": "base64",
                    "content": base64.b64encode(json.dumps(pkg).encode()).decode(),
                }
            raise AssertionError(f"Unexpected path {path}")

    repo = Repository(
        id=UUID("00000000-0000-0000-0000-000000000099"),
        tenant_id=UUID("00000000-0000-0000-0000-000000000001"),
        installation_id=UUID("00000000-0000-0000-0000-000000000002"),
        github_id=123,
        full_name="stashdev-arcade/tile-tangle-bot",
        default_branch="main",
        is_private=False,
    )
    detected = await detect_repo_stack(FakeAccess(), repo)
    assert detected.stack == "node-npm"
    assert detected.base_image == "node:22-slim"
    assert detected.setup_commands == []
    assert detected.verify_setup is None
    assert detected.verify_commands == ["npm test"]
    assert detected.has_dependencies is False
    assert detected.has_lockfile is False


async def test_entitlements_agents_and_deploy_bots_gating(platform):
    api = platform.client
    repo = await platform.install()

    # Default FREE/PRO plan gates plan and build
    ent = (await api.get("/api/v1/entitlements")).json()
    assert ent["agents"]["triage"]["allowed"] is True
    assert ent["agents"]["plan"]["allowed"] is False
    assert ent["agents"]["build"]["allowed"] is False

    dry = await api.post(
        f"/api/v1/repos/{repo['id']}/deploy-bots",
        json={
            "agents": ["triage", "fix", "plan", "build"],
            "stack_preset": "node-npm",
            "setup_commands": [],
            "verify_commands": ["npm test"],
            "dry_run": True,
        },
    )
    assert dry.status_code == 200, dry.text
    d = dry.json()
    assert set(d["gated_agents"]) == {"build", "plan"}
    assert d["policy"]["agents"]["plan"]["enabled"] is False
    assert d["policy"]["agents"]["build"]["enabled"] is False
    assert d["policy"]["agents"]["fix"]["enabled"] is True
    assert d["environment"]["setupCommands"] == []
    assert d["policy"]["verify"]["setup"] is None


async def test_plan_boards_crud_and_mark_done_guard(platform):
    api = platform.client
    repo = await platform.register()

    async with platform.app.state.db.tenant_session(UUID(repo["tenant_id"])) as s:
        board = PlanBoard(
            tenant_id=UUID(repo["tenant_id"]),
            repo_id=UUID(repo["id"]),
            issue_number=2,
            issue_title="Bookmarklet too large",
        )
        s.add(board)
        await s.flush()
        t1 = PlanItem(
            tenant_id=UUID(repo["tenant_id"]),
            board_id=board.id,
            key="TTB-1",
            position=0,
            title="Split loader from bundle",
            file_scope=["build.mjs"],
            depends_on=[],
            status="proposed",
        )
        s.add(t1)
        await s.flush()
        board_id = str(board.id)
        t1_id = str(t1.id)

    boards = (await api.get("/api/v1/plan-boards")).json()
    assert len(boards) == 1
    assert boards[0]["issue_number"] == 2
    assert boards[0]["issue_title"] == "Bookmarklet too large"
    assert boards[0]["total_tasks"] == 1

    # Approve all
    approved = (await api.post(f"/api/v1/plan-boards/{board_id}/approve-all")).json()
    assert approved["approved_tasks"] == 1
    assert approved["tasks"][0]["ready_to_build"] is True

    # Mark Done without merged PR is rejected (Audit #13)
    bad_done = await api.patch(
        f"/api/v1/plan-boards/{board_id}/tasks/{t1_id}",
        json={"status": "done"},
    )
    assert bad_done.status_code == 409

    # Add a second task depending on TTB-1
    t2 = (
        await api.post(
            f"/api/v1/plan-boards/{board_id}/tasks",
            json={
                "title": "Add bookmarklet size test",
                "file_scope": ["test.mjs"],
                "depends_on": ["TTB-1"],
            },
        )
    ).json()
    assert t2["key"].startswith("P-") or "-" in t2["key"]
    assert t2["blocked_by"] == ["TTB-1"]

    # Delete proposed task works
    del_res = await api.delete(f"/api/v1/plan-boards/{board_id}/tasks/{t2['id']}")
    assert del_res.status_code == 204


async def test_quality_gate_token_budget_and_invite_preview(platform):
    # Quality gate
    ok, reason = is_substantive_patch("")
    assert not ok and "empty" in reason.lower()

    comment_only = (
        "diff --git a/build.mjs b/build.mjs\n"
        "--- a/build.mjs\n"
        "+++ b/build.mjs\n"
        "@@ -1,2 +1,3 @@\n"
        "+// just a comment\n"
        "+   \n"
    )
    ok2, reason2 = is_substantive_patch(comment_only)
    assert not ok2 and "comment" in reason2.lower()

    real_patch = (
        "diff --git a/build.mjs b/build.mjs\n"
        "--- a/build.mjs\n"
        "+++ b/build.mjs\n"
        "@@ -1,2 +1,2 @@\n"
        "-const x = 1;\n"
        "+const x = 2;\n"
    )
    ok3, _ = is_substantive_patch(real_patch)
    assert ok3

    # Token budget & compaction
    assert default_run_token_budget("openai/gpt-4o-mini") >= 200_000
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "req"},
        {"role": "tool", "content": "x" * 5000},
        {"role": "assistant", "content": "a1"},
        {"role": "tool", "content": "y" * 5000},
        {"role": "assistant", "content": "a2"},
        {"role": "tool", "content": "z" * 100},
        {"role": "assistant", "content": "a3"},
        {"role": "tool", "content": "w" * 100},
    ]
    compacted = compact_messages(msgs, keep_tail=4, max_tool_chars=500)
    assert len(compacted[2]["content"]) < 700
    assert "compacted" in compacted[2]["content"]

    # Invite preview (Audit #8)
    inv_404 = await platform.client.get("/api/v1/team/invites/inv_nonexistent_token")
    assert inv_404.status_code == 404

    # Approvals 404 wording (Audit #18)
    app_404 = await platform.client.post(
        "/api/v1/approvals/00000000-0000-0000-0000-000000000999/decision",
        json={"decision": "reject"},
    )
    assert app_404.status_code == 404
    assert app_404.json()["detail"] == "Run not found"
