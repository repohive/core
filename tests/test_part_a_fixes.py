from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
from repohive_api.app import create_app
from repohive_api.runtime import ApiDependencies, MemoryStarter
from repohive_api.security import hash_session_token
from repohive_api.settings import ApiSettings
from repohive_db import (
    GithubInstallation,
    PasswordResetToken,
    PolicySnapshot,
    Repository,
    WebhookDelivery,
    WriteActionReceipt,
)
from sqlalchemy import select


def _make_app(tmp_path, *, seed: bool = True, starter: MemoryStarter | None = None):
    starter = starter or MemoryStarter()
    app = create_app(
        ApiSettings(
            database_url=f"sqlite+aiosqlite:///{tmp_path}/part_a.db",
            temporal_host=None,
            dashboard_url="http://localhost:3000",
            api_public_url="https://api.repohive.test",
            self_hosted=False,
            repohive_env="development",
            enable_dev_endpoints=True,
            seed_demo_data=seed,
            github_webhook_secret="whsec_test_secret",
        ),
        ApiDependencies(workflow_starter=starter),
    )
    return app, starter


async def _signup(client: httpx.AsyncClient, email: str, password: str = "password1234", name: str = "Owner"):
    r = await client.post(
        "/api/v1/auth/signup",
        json={"email": email, "password": password, "name": name, "workspace_name": f"{name} WS"},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _stub_revert_github(app, *, merged: bool = True, conflict: bool = False):
    calls: list[tuple[str, str]] = []

    class _Access:
        prefix = "/repos/acme/app"

        async def headers(self, **permissions):
            return {}

        class client:  # noqa: N801
            @staticmethod
            async def request(method, url, json=None, headers=None):
                calls.append((method, url))
                if method == "GET" and url.endswith("/pulls/99"):
                    return httpx.Response(
                        200,
                        json={
                            "number": 99,
                            "title": "Add broken cache",
                            "state": "closed" if merged else "open",
                            "merged": merged,
                            "merged_at": "2026-12-27T10:00:00Z" if merged else None,
                            "merge_commit_sha": "merge1111" if merged else None,
                            "base": {"ref": "main"},
                            "head": {"ref": "agent/fix-99"},
                        },
                    )
                if method == "GET" and url.endswith("/git/commits/merge1111"):
                    return httpx.Response(
                        200,
                        json={"sha": "merge1111", "parents": [{"sha": "parent0000"}]},
                    )
                if method == "GET" and url.endswith("/compare/parent0000...merge1111"):
                    return httpx.Response(
                        200,
                        json={
                            "files": [
                                {"filename": "src/app.py", "status": "modified", "sha": "blob_after"},
                                {"filename": "src/extra.py", "status": "added", "sha": "blob_extra"},
                            ]
                        },
                    )
                if method == "GET" and url.endswith("/git/ref/heads/main"):
                    return httpx.Response(200, json={"object": {"sha": "basetip2222"}})
                if method == "GET" and url.endswith("/git/commits/basetip2222"):
                    return httpx.Response(200, json={"tree": {"sha": "basetree3333"}})
                if method == "GET" and url.endswith("/git/trees/parent0000?recursive=1"):
                    return httpx.Response(
                        200,
                        json={
                            "tree": [
                                {"path": "src/app.py", "mode": "100644", "type": "blob", "sha": "blob_before"}
                            ]
                        },
                    )
                if method == "GET" and url.endswith("/git/trees/basetip2222?recursive=1"):
                    return httpx.Response(
                        200,
                        json={
                            "tree": [
                                {
                                    "path": "src/app.py",
                                    "mode": "100644",
                                    "type": "blob",
                                    "sha": "blob_diverged" if conflict else "blob_after",
                                },
                                {
                                    "path": "src/extra.py",
                                    "mode": "100644",
                                    "type": "blob",
                                    "sha": "blob_extra",
                                },
                            ]
                        },
                    )
                if method == "POST" and url.endswith("/git/trees"):
                    assert json is not None
                    assert json["base_tree"] == "basetree3333"
                    paths = {item["path"]: item["sha"] for item in json["tree"]}
                    assert paths == {"src/app.py": "blob_before", "src/extra.py": None}
                    return httpx.Response(201, json={"sha": "newtree4444"})
                if method == "POST" and url.endswith("/git/commits"):
                    return httpx.Response(201, json={"sha": "newcommit5555"})
                if method == "POST" and url.endswith("/git/refs"):
                    assert json is not None
                    assert json["ref"].startswith("refs/heads/repohive/revert/pr-99-")
                    return httpx.Response(201, json={"ref": json["ref"]})
                if method == "POST" and url.endswith("/pulls"):
                    return httpx.Response(
                        201,
                        json={"html_url": "https://github.com/acme/app/pull/100", "number": 100},
                    )
                return httpx.Response(404, json={"message": f"Unexpected {method} {url}"})

    app.state.access = lambda installation, repo: _Access()
    return calls


async def test_rollback_revert_merged_pr_and_restore_policy(tmp_path):
    app, _ = _make_app(tmp_path, seed=True)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as client,
    ):
        auth = await _signup(client, "rb@repohive.dev")
        tid = UUID(auth["tenant"]["id"])
        assert (await client.post("/api/v1/billing/dev-switch-plan", json={"plan": "PRO"})).status_code == 200

        async with app.state.db.tenant_session(tid) as s:
            repos = (await s.scalars(select(Repository).where(Repository.tenant_id == tid))).all()
            r1 = repos[0]
            r2 = repos[1] if len(repos) > 1 else repos[0]
            rec_merge = WriteActionReceipt(
                tenant_id=tid,
                repo_id=r1.id,
                repo_full_name=r1.full_name,
                action_type="pr_merged",
                pr_number=99,
                merge_commit_sha="merge1111",
                status="active",
            )
            rec_pol_ok = WriteActionReceipt(
                tenant_id=tid,
                repo_id=r1.id,
                repo_full_name=r1.full_name,
                action_type="policy_updated",
                status="active",
            )
            rec_pol_single = WriteActionReceipt(
                tenant_id=tid,
                repo_id=r2.id,
                repo_full_name=r2.full_name,
                action_type="policy_updated",
                status="active",
            )
            s.add_all([rec_merge, rec_pol_ok, rec_pol_single])
            await s.flush()
            merge_id, pol_ok_id, pol_single_id = rec_merge.id, rec_pol_ok.id, rec_pol_single.id

        # 1. Unmerged PR -> 409, receipt stays active
        _stub_revert_github(app, merged=False)
        r_unmerged = await client.post(
            f"/api/v1/rollbacks/{merge_id}/execute",
            json={"strategy": "revert_merged_pr", "reason": "Try unmerged"},
        )
        assert r_unmerged.status_code == 409

        # 2. Diverged base branch -> 409 conflict, receipt stays active
        _stub_revert_github(app, merged=True, conflict=True)
        r_conflict = await client.post(
            f"/api/v1/rollbacks/{merge_id}/execute",
            json={"strategy": "revert_merged_pr", "reason": "Try conflict"},
        )
        assert r_conflict.status_code == 409
        assert "conflict" in r_conflict.json()["detail"].lower()

        # 3. Clean merged PR revert -> 200, opens revert PR and marks rolled_back
        _stub_revert_github(app, merged=True, conflict=False)
        r_ok = await client.post(
            f"/api/v1/rollbacks/{merge_id}/execute",
            json={"strategy": "revert_merged_pr", "reason": "Revert regression"},
        )
        assert r_ok.status_code == 200, r_ok.text
        assert r_ok.json()["status"] == "rolled_back"
        assert r_ok.json()["rollback_pr_url"] == "https://github.com/acme/app/pull/100"

        # 4. restore_policy with only 1 snapshot -> 409
        r_pol_409 = await client.post(
            f"/api/v1/rollbacks/{pol_single_id}/execute",
            json={"strategy": "restore_policy", "reason": "No prior snapshot"},
        )
        assert r_pol_409.status_code == 409

        # 5. restore_policy with 2+ snapshots -> 200, creates restored snapshot v3 & marks rolled_back
        r_pol_ok = await client.post(
            f"/api/v1/rollbacks/{pol_ok_id}/execute",
            json={"strategy": "restore_policy", "reason": "Undo policy change"},
        )
        assert r_pol_ok.status_code == 200, r_pol_ok.text
        assert r_pol_ok.json()["status"] == "rolled_back"
        async with app.state.db.tenant_session(tid) as s:
            snaps = (
                await s.scalars(
                    select(PolicySnapshot)
                    .where(PolicySnapshot.repo_id == r1.id)
                    .order_by(PolicySnapshot.version.desc())
                )
            ).all()
            assert snaps[0].version == 3


async def test_webhook_replay_real_dispatch_and_sse_streaming(tmp_path):
    app, starter = _make_app(tmp_path, seed=False)

    class _FakeRepoAccess:
        async def read_file(self, path: str, ref: str):
            if path == ".agents/policy.json":
                return json.dumps({"agents": {"triage": {"enabled": True}}})
            return None

        async def get(self, path: str, **kwargs):
            if path == "":
                return {"default_branch": "main"}
            if path.startswith("/branches/"):
                return {"commit": {"sha": "a" * 40}}
            if path.startswith("/git/commits/"):
                return {"tree": {"sha": "b" * 40}}
            if path.startswith("/git/trees/"):
                return {
                    "truncated": False,
                    "tree": [
                        {
                            "path": ".agents/policy.json",
                            "mode": "100644",
                            "type": "blob",
                            "sha": "c" * 40,
                            "size": 64,
                        }
                    ],
                }
            if path.startswith("/git/blobs/"):
                import base64

                encoded = base64.b64encode(
                    json.dumps({"agents": {"triage": {"enabled": True}}}).encode()
                ).decode()
                return {"encoding": "base64", "content": encoded}
            return {}

        async def permission(self, login: str):
            return "write"

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as client,
    ):
        app.state.access = lambda install, repo: _FakeRepoAccess()
        auth = await _signup(client, "wh@repohive.dev")
        tid = UUID(auth["tenant"]["id"])
        assert (await client.post("/api/v1/billing/dev-switch-plan", json={"plan": "PRO"})).status_code == 200

        async with app.state.db.tenant_session(tid) as s:
            inst = GithubInstallation(
                tenant_id=tid,
                github_id=777111,
                account_login="acme",
                permissions={"issues": "write"},
            )
            s.add(inst)
            await s.flush()
            repo = Repository(
                tenant_id=tid,
                installation_id=inst.id,
                github_id=888222,
                full_name="acme/demo",
                default_branch="main",
                is_private=False,
                enabled=True,
                paused=False,
            )
            s.add(repo)
            await s.flush()
            # Add a BYOK key so entitlements allow dispatch
            from repohive_db import WorkspaceSettings

            ws = await s.get(WorkspaceSettings, tid)
            ws.openai_api_key_enc = "enc_dummy"

            payload = {
                "action": "opened",
                "installation": {"id": 777111},
                "repository": {
                    "id": 888222,
                    "full_name": "acme/demo",
                    "private": False,
                    "fork": False,
                    "default_branch": "main",
                },
                "sender": {"id": 10, "login": "alice", "type": "User"},
                "issue": {
                    "number": 7,
                    "title": "Bug report",
                    "body": "Something broke",
                    "author_association": "OWNER",
                    "user": {"id": 10, "login": "alice", "type": "User"},
                },
            }
            delivery = WebhookDelivery(
                tenant_id=tid,
                delivery_id="del-real-1",
                event="issues",
                repo_full_name="acme/demo",
                status="processed",
                payload_json=payload,
                replayed_count=0,
            )
            missing_delivery = WebhookDelivery(
                tenant_id=tid,
                delivery_id="del-empty-1",
                event="issues",
                repo_full_name="acme/demo",
                status="processed",
                payload_json=None,
                replayed_count=0,
            )
            s.add_all([delivery, missing_delivery])
            await s.flush()

        # Replay real payload -> creates and dispatches a new AgentRun
        r1 = await client.post("/api/v1/logs/webhooks/del-real-1/replay")
        assert r1.status_code == 200, r1.text
        d1 = r1.json()
        assert d1["status"] == "replayed", d1.get("replay_error")
        assert d1["replayed_count"] == 1
        assert d1["triggered_run_id"] is not None
        assert len(starter.runs) == 1

        # Second replay creates a distinct run (no idempotency collision)
        r2 = await client.post("/api/v1/logs/webhooks/del-real-1/replay")
        assert r2.status_code == 200, r2.text
        assert r2.json()["triggered_run_id"] != d1["triggered_run_id"]
        assert len(starter.runs) == 2

        # Missing payload -> status failed with error detail
        r_fail = await client.post("/api/v1/logs/webhooks/del-empty-1/replay")
        assert r_fail.status_code == 200
        assert r_fail.json()["status"] == "failed"
        assert r_fail.json()["replay_error"]

        # Continuous SSE streaming: poll 2 times with short interval and verify event stream format
        sse = await client.get("/api/v1/logs/stream?max_polls=2&poll_interval=1.0")
        assert sse.status_code == 200
        assert "text/event-stream" in sse.headers["content-type"]
        assert "event: log" in sse.text
        assert "event: heartbeat" in sse.text


async def test_team_rbac_invites_and_last_owner_protection(tmp_path):
    app, _ = _make_app(tmp_path, seed=False)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as c_owner,
        httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as c_member,
    ):
        owner_auth = await _signup(c_owner, "owner@acme.dev", name="Owner")
        member_auth = await _signup(c_member, "dev@acme.dev", name="Dev")
        owner_uid = owner_auth["user"]["id"]
        member_uid = member_auth["user"]["id"]

        # Gated on FREE
        assert (await c_owner.get("/api/v1/team/members")).status_code == 402

        # Upgrade to TEAM
        assert (await c_owner.post("/api/v1/billing/dev-switch-plan", json={"plan": "TEAM"})).status_code == 200

        # List members
        listed = await c_owner.get("/api/v1/team/members")
        assert listed.status_code == 200
        assert len(listed.json()["members"]) == 1
        assert listed.json()["members"][0]["role"] == "owner"

        # Last owner cannot be demoted or removed
        assert (
            await c_owner.patch(f"/api/v1/team/members/{owner_uid}", json={"role": "maintainer"})
        ).status_code == 409
        assert (await c_owner.delete(f"/api/v1/team/members/{owner_uid}")).status_code == 409

        # Create invite & revoke it
        inv_rev = await c_owner.post(
            "/api/v1/team/invites", json={"email": "dev@acme.dev", "role": "viewer"}
        )
        assert inv_rev.status_code == 201
        rev_token = inv_rev.json()["invite_url"].rsplit("/", 1)[-1]
        assert (await c_owner.delete(f"/api/v1/team/invites/{inv_rev.json()['id']}")).status_code == 204
        assert (await c_member.post(f"/api/v1/team/invites/{rev_token}/accept")).status_code == 410

        # Create active invite and accept as second user
        inv = await c_owner.post(
            "/api/v1/team/invites", json={"email": "dev@acme.dev", "role": "maintainer"}
        )
        assert inv.status_code == 201
        token = inv.json()["invite_url"].rsplit("/", 1)[-1]

        acc = await c_member.post(f"/api/v1/team/invites/{token}/accept")
        assert acc.status_code == 200, acc.text
        assert acc.json()["role"] == "maintainer"
        assert acc.json()["tenant_id"] == owner_auth["tenant"]["id"]

        # Maintainer cannot create invites (403)
        assert (
            await c_member.post("/api/v1/team/invites", json={"role": "viewer"})
        ).status_code == 403

        # Owner updates member role -> viewer, then removes member
        upd = await c_owner.patch(f"/api/v1/team/members/{member_uid}", json={"role": "viewer"})
        assert upd.status_code == 200
        assert upd.json()["role"] == "viewer"

        rem = await c_owner.delete(f"/api/v1/team/members/{member_uid}")
        assert rem.status_code == 204


async def test_password_reset_flow_and_session_invalidation(tmp_path):
    app, _ = _make_app(tmp_path, seed=False)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as client,
    ):
        auth = await _signup(client, "resetme@acme.dev", password="oldpassword1")
        uid = UUID(auth["user"]["id"])

        # Nonexistent email still returns 200 generic
        r_none = await client.post(
            "/api/v1/auth/forgot-password", json={"email": "nobody@acme.dev"}
        )
        assert r_none.status_code == 200
        assert "rst_" not in r_none.text

        # Existing email returns 200 generic and creates token row
        r_ok = await client.post(
            "/api/v1/auth/forgot-password", json={"email": "resetme@acme.dev"}
        )
        assert r_ok.status_code == 200
        assert "rst_" not in r_ok.text

        # Insert a known raw token for reset verification + an expired token
        known_raw = "rst_known_valid_reset_token_12345"
        expired_raw = "rst_known_expired_reset_token_123"
        async with app.state.db.raw_session() as raw:
            tokens = (
                await raw.scalars(
                    select(PasswordResetToken).where(PasswordResetToken.user_id == uid)
                )
            ).all()
            assert len(tokens) == 1
            raw.add(
                PasswordResetToken(
                    user_id=uid,
                    token_hash=hash_session_token(known_raw),
                    expires_at=datetime.now(UTC) + timedelta(minutes=30),
                )
            )
            raw.add(
                PasswordResetToken(
                    user_id=uid,
                    token_hash=hash_session_token(expired_raw),
                    expires_at=datetime.now(UTC) - timedelta(minutes=5),
                )
            )

        # Expired token rejected
        assert (
            await client.post(
                "/api/v1/auth/reset-password",
                json={"token": expired_raw, "new_password": "newpassword1"},
            )
        ).status_code == 400

        # Valid reset succeeds and invalidates existing session
        reset_res = await client.post(
            "/api/v1/auth/reset-password",
            json={"token": known_raw, "new_password": "newpassword1"},
        )
        assert reset_res.status_code == 200
        assert reset_res.json()["status"] == "password_reset"

        # Reusing token fails
        assert (
            await client.post(
                "/api/v1/auth/reset-password",
                json={"token": known_raw, "new_password": "anotherpassword"},
            )
        ).status_code == 400

        # Old session cookie is now rejected
        me_after = await client.get("/api/v1/auth/me")
        assert me_after.status_code == 401

        # Old password fails, new password succeeds
        assert (
            await client.post(
                "/api/v1/auth/login",
                json={"email": "resetme@acme.dev", "password": "oldpassword1"},
            )
        ).status_code == 401
        login_new = await client.post(
            "/api/v1/auth/login",
            json={"email": "resetme@acme.dev", "password": "newpassword1"},
        )
        assert login_new.status_code == 200
