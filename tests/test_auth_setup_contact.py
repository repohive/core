import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
from repohive_api import auth
from repohive_api.app import create_app
from repohive_api.runtime import ApiDependencies, MemoryStarter
from repohive_api.settings import ApiSettings
from repohive_db import UserSession, WorkspaceSettings
from sqlalchemy import update


async def _make_app(tmp_path, *, github_http=None, repo_access=None):
    starter = MemoryStarter()
    app = create_app(
        ApiSettings(
            database_url=f"sqlite+aiosqlite:///{tmp_path}/auth.db",
            temporal_host=None,
            dashboard_url="http://localhost:3000",
            api_public_url="http://localhost:8000",
            self_hosted=True,
        ),
        ApiDependencies(
            workflow_starter=starter,
            github_http_client=github_http,
            repo_access=repo_access,
        ),
    )
    return app


async def test_auth_signup_login_me_logout_and_401(tmp_path):
    app = await _make_app(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as client,
    ):
        # Unauthenticated requests to protected routes return 401
        for path in ("/api/v1/auth/me", "/api/v1/repos", "/api/v1/settings", "/api/v1/setup/status"):
            assert (await client.get(path)).status_code == 401

        # Public health works without auth
        assert (await client.get("/api/v1/health")).status_code == 200

        # Sign up creates user + tenant + sets HTTP-only cookie + returns bearer token
        signup = await client.post(
            "/api/v1/auth/signup",
            json={
                "email": "Tushar@Example.com",
                "password": "super-secret-password",
                "name": "Tushar Singh",
                "workspace_name": "RepoHive Labs",
            },
        )
        assert signup.status_code == 201, signup.text
        data = signup.json()
        assert data["user"]["email"] == "tushar@example.com"
        assert data["role"] == "owner"
        assert data["access_token"].startswith("rs_")
        assert "repohive_session" in signup.cookies

        # Duplicate email rejected
        dup = await client.post(
            "/api/v1/auth/signup",
            json={
                "email": "tushar@example.com",
                "password": "super-secret-password",
                "name": "Tushar",
            },
        )
        assert dup.status_code == 409

        # Cookie-based /me works
        me = await client.get("/api/v1/auth/me")
        assert me.status_code == 200
        assert me.json()["user"]["email"] == "tushar@example.com"
        assert me.json()["onboarding"]["completed"] is False

        # Logout revokes session and clears cookie
        out = await client.post("/api/v1/auth/logout")
        assert out.status_code == 200
        assert (await client.get("/api/v1/auth/me")).status_code == 401

        # Login issues fresh session
        bad = await client.post(
            "/api/v1/auth/login",
            json={"email": "tushar@example.com", "password": "wrong-password"},
        )
        assert bad.status_code == 401

        ok = await client.post(
            "/api/v1/auth/login",
            json={"email": "tushar@example.com", "password": "super-secret-password"},
        )
        assert ok.status_code == 200
        token = ok.json()["access_token"]
        assert (
            await client.get("/api/v1/setup/status", headers={"Authorization": f"Bearer {token}"})
        ).status_code == 200


async def test_cookie_session_projection_is_minimal_and_private(tmp_path, monkeypatch):
    app = await _make_app(tmp_path)
    path = "/api/v1/auth/session"
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as client,
    ):
        app.state.settings.dev_auth = True
        assert (await client.get("/api/v1/auth/me")).status_code == 200
        missing = await client.get(path)
        assert missing.status_code == 401
        assert missing.headers["cache-control"] == "private, no-store"
        app.state.settings.dev_auth = False

        credentials = {"email": "member@example.test", "password": "example-password"}
        signup = await client.post("/api/v1/auth/signup", json={**credentials, "name": "Member"})
        assert signup.status_code == 201
        data = signup.json()
        tid = data["tenant"]["id"]
        token = signup.cookies["repohive_session"]
        cookie = f"repohive_session={token}"
        bearer = {"Authorization": f"Bearer {token}"}

        async def no_onboarding(*args):
            raise AssertionError("session checks must not assemble the workspace profile")

        with monkeypatch.context() as patch:
            patch.setattr(auth, "compute_setup_status", no_onboarding)
            verified = await client.get(path, headers={"Cookie": f"theme=dark; {cookie}"})
        assert verified.status_code == 200
        assert verified.json() == {"user_id": data["user"]["id"], "tenant_id": tid}
        assert verified.headers["cache-control"] == "private, no-store"
        assert "cookie" in verified.headers["vary"].lower()
        assert "set-cookie" not in verified.headers

        client.cookies.clear()
        assert (await client.get("/api/v1/auth/me", headers=bearer)).status_code == 200
        # OF-67: tolerate duplicate cookies (prefer the valid one)
        for dup_headers in [
            {"Cookie": f"{cookie}; {cookie}"},
            {"Cookie": f"repohive_session=; {cookie}"},
            {"Cookie": f"repohive_session=rs_{'0' * 32}_{'a' * 43}; {cookie}"},
        ]:
            dup_ok = await client.get(path, headers=dup_headers)
            assert dup_ok.status_code == 200

        for headers in [
            bearer,
            {**bearer, "Cookie": cookie},
            {"Cookie": f"theme={'x' * 8200}; {cookie}"},
            {"Cookie": "repohive_session=invalid"},
            {"Cookie": cookie.replace(UUID(tid).hex, "1" * 32)},
        ]:
            invalid = await client.get(path, headers=headers)
            assert invalid.status_code == 401
            assert invalid.headers["cache-control"] == "private, no-store"
            assert token not in invalid.text

        await client.post("/api/v1/auth/logout", headers={"Cookie": cookie})
        assert (await client.get(path, headers={"Cookie": cookie})).status_code == 401
        assert (await client.post("/api/v1/auth/login", json=credentials)).status_code == 200
        assert (await client.get(path)).status_code == 200
        async with app.state.db.tenant_session(UUID(tid)) as session:
            await session.execute(
                update(UserSession)
                .where(UserSession.tenant_id == UUID(tid))
                .values(expires_at=datetime.now(UTC) - timedelta(seconds=10))
            )
        assert (await client.get(path)).status_code == 401


async def test_encrypted_settings_manifest_and_llm_test(tmp_path):
    def gh_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/app-manifests/code-123/conversions":
            return httpx.Response(
                200,
                json={
                    "id": 987654,
                    "slug": "repohive-selfhosted",
                    "pem": "-----BEGIN RSA PRIVATE KEY-----\nMOCKKEYDATA\n-----END RSA PRIVATE KEY-----",
                    "webhook_secret": "whsec_live_supersecret_9999",
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(gh_handler)) as gh_client:
        app = await _make_app(tmp_path, github_http=gh_client)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                base_url="http://test", transport=httpx.ASGITransport(app=app)
            ) as client,
        ):
            signup = await client.post(
                "/api/v1/auth/signup",
                json={"email": "ops@example.com", "password": "password123", "name": "Ops"},
            )
            assert signup.status_code == 201
            tid = signup.json()["tenant"]["id"]

            # Build GitHub App Manifest
            man = await client.post(
                "/api/v1/setup/github-manifest",
                json={"app_name": "Acme RepoHive", "public_url": "https://api.acme.dev"},
            )
            assert man.status_code == 200
            mdata = man.json()
            assert mdata["action_url"] == "https://github.com/settings/apps/new"
            assert mdata["manifest"]["hook_attributes"]["url"] == "https://api.acme.dev/webhooks/github"
            assert json.loads(mdata["manifest_json"])["name"] == "Acme RepoHive"

            # Exchange manifest code via callback
            cb = await client.get(
                "/api/v1/setup/github-manifest/callback",
                params={"code": "code-123", "state": mdata["state"]},
                follow_redirects=False,
            )
            assert cb.status_code == 302
            assert "/dashboard/setup?github=connected&slug=repohive-selfhosted" in cb.headers["location"]

            # Verify secrets are encrypted at rest and masked in API responses
            settings_resp = await client.get("/api/v1/settings")
            assert settings_resp.status_code == 200
            sdata = settings_resp.json()
            assert sdata["github_app_id"] == "987654"
            assert sdata["github_app_slug"] == "repohive-selfhosted"
            assert sdata["github_private_key_configured"] is True
            assert "MOCKKEYDATA" not in (sdata["github_private_key_hint"] or "")
            assert sdata["github_webhook_secret_configured"] is True
            assert sdata["github_webhook_secret_hint"] == "whs...9999"

            # Update LLM BYOK keys and verify encryption + test endpoint
            llm_resp = await client.put(
                "/api/v1/settings/llm",
                json={
                    "llm_mode": "byok",
                    "default_model": "openai/gpt-4o",
                    "fallback_models": ["anthropic/claude-3-5-sonnet"],
                    "openai_api_key": "sk-proj-testkey1234567890",
                },
            )
            assert llm_resp.status_code == 200
            assert llm_resp.json()["openai_configured"] is True
            assert llm_resp.json()["openai_key_hint"] == "sk-...7890"

            # Verify raw DB column does not contain plaintext
            from uuid import UUID

            async with app.state.db.tenant_session(UUID(tid)) as s:
                ws = await s.get(WorkspaceSettings, UUID(tid))
                assert ws is not None
                assert ws.openai_api_key_enc is not None
                assert ws.openai_api_key_enc.startswith("v1:")
                assert "sk-proj-testkey" not in ws.openai_api_key_enc

            from unittest.mock import AsyncMock
            app.state.llm_test_completion = AsyncMock(return_value={"ok": True})
            test_ok = await client.post(
                "/api/v1/settings/llm/test", json={"provider": "openai"}
            )
            assert test_ok.status_code == 200
            assert test_ok.json()["ok"] is True

            rt = await client.put(
                "/api/v1/settings/runtime",
                json={"sandbox_driver": "ecs", "max_concurrency": 8},
            )
            assert rt.status_code == 200
            assert rt.json()["sandbox_driver"] == "ecs"
            assert rt.json()["max_concurrency"] == 8


async def test_deploy_bots_dry_run_and_pr_creation(platform):
    api = platform.client
    repo = await platform.install()

    # Dry-run returns validated .agents/ previews without mutating GitHub
    dry = await api.post(
        f"/api/v1/repos/{repo['id']}/deploy-bots",
        json={
            "agents": ["triage", "fix", "review"],
            "stack_preset": "python-uv",
            "auto_merge_enabled": True,
            "auto_merge_paths": ["docs/**"],
            "self_dogfood": True,
            "dry_run": True,
        },
    )
    assert dry.status_code == 200, dry.text
    ddata = dry.json()
    assert ddata["dry_run"] is True
    assert ddata["status"] == "preview"
    paths = [f["path"] for f in ddata["files"]]
    assert ".agents/policy.json" in paths
    assert ".agents/environment.json" in paths
    assert ".agents/skills/triage.md" in paths
    assert ddata["policy"]["verify"]["commands"] == ["uv run ruff check .", "uv run pytest -q"]

    # Live deploy activates repo, records self-dogfooding, and opens PR via mocked GitHub
    live = await api.post(
        f"/api/v1/repos/{repo['id']}/deploy-bots",
        json={
            "agents": ["triage", "fix", "review"],
            "stack_preset": "python-uv",
            "self_dogfood": True,
            "dry_run": False,
        },
    )
    assert live.status_code == 200, live.text
    ldata = live.json()
    assert ldata["dry_run"] is False
    assert ldata["status"] == "pr_opened"
    assert ldata["pr_url"] == "https://github.com/acme/project/pull/17"
    assert ldata["self_dogfood"] is True

    status = (await api.get("/api/v1/setup/status")).json()
    assert status["repos_activated"] == 1
    assert status["self_dogfood_active"] is True
    assert status["self_dogfood_repo"] == "acme/project"


async def test_public_contact_endpoint_and_oauth_notice(tmp_path):
    app = await _make_app(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as client,
    ):
        # Invalid email rejected
        bad = await client.post(
            "/api/v1/public/contact",
            json={
                "name": "Jane Doe",
                "email": "not-an-email",
                "topic": "enterprise",
                "message": "We want to deploy RepoHive on our VPC.",
            },
        )
        assert bad.status_code == 422

        # Valid submission persisted
        ok = await client.post(
            "/api/v1/public/contact",
            json={
                "name": "Jane Doe",
                "email": "jane@acme.dev",
                "company": "Acme Engineering",
                "topic": "enterprise",
                "message": "We want to deploy RepoHive on our VPC with ECS Fargate.",
            },
        )
        assert ok.status_code == 201, ok.text
        cdata = ok.json()
        assert cdata["status"] == "received"
        assert cdata["id"]

        # Unconfigured GitHub OAuth returns structured 503
        oauth = await client.get("/api/v1/auth/github/start")
        assert oauth.status_code == 503
        assert "GITHUB_OAUTH_CLIENT_ID" in oauth.json()["detail"]


async def test_workspace_settings_and_cloud_webhook_secret(tmp_path, monkeypatch):
    import hashlib
    import hmac

    import pytest
    from pydantic import BaseModel
    from repohive_llm import LLMRouter
    from repohive_worker.settings import WorkerSettings

    # Per-workspace LLM keys and the legacy PEM name remain outside server settings.
    assert "github_private_key_pem" not in ApiSettings.model_fields
    assert "litellm_models" not in WorkerSettings.model_fields

    monkeypatch.setenv("GITHUB_APP_ID", "12345")
    monkeypatch.setenv("GITHUB_APP_SLUG", "env-slug")
    monkeypatch.setenv("GITHUB_PRIVATE_KEY_PEM", "-----BEGIN RSA PRIVATE KEY-----\nENV\n-----END RSA PRIVATE KEY-----")
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "env-webhook-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-should-be-ignored")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env-should-be-ignored")

    # LLMRouter with require_resolver=True must NOT fall back to OPENAI_API_KEY in env
    class _Out(BaseModel):
        answer: str

    async def _empty_resolver(_tid, _provider):
        return None

    router = LLMRouter(
        ["openai/gpt-4o-mini"],
        key_resolver=_empty_resolver,
        require_resolver=True,
    )
    from uuid import uuid4

    with pytest.raises(RuntimeError, match="No LLM provider API key is configured"):
        await router.complete(
            uuid4(),
            [{"role": "user", "content": "hi"}],
            _Out,
            byok=False,
        )

    app = await _make_app(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as client,
    ):
        signup = await client.post(
            "/api/v1/auth/signup",
            json={
                "email": "uionly@example.com",
                "password": "password1234",
                "name": "UI Only",
                "workspace_name": "UI Workspace",
            },
        )
        assert signup.status_code == 201

        # 1. Initially all items are unconfigured despite env vars
        st = (await client.get("/api/v1/setup/status")).json()
        assert st["self_hosted"] is True
        assert st["cloud_github_app_configured"] is False
        assert st["github_install_url"] is None
        assert st["github_configured"] is False
        assert st["github_connected"] is False
        assert st["github_app_slug"] is None
        assert st["llm_configured"] is False
        items = {item["key"]: item for item in st["items"]}
        assert items["github_app"]["configured"] is False
        assert items["github_app"]["href"] == "/dashboard/settings?tab=github"
        assert items["llm_provider"]["configured"] is False
        assert items["llm_provider"]["href"] == "/dashboard/settings?tab=llm"
        assert items["repositories"]["configured"] is False
        assert items["repositories"]["href"] == "/dashboard/repos"

        # A valid hosted delivery without an installation is acknowledged.
        payload = b'{"action":"opened"}'
        env_sig = "sha256=" + hmac.new(b"env-webhook-secret", payload, hashlib.sha256).hexdigest()
        unlinked = await client.post(
            "/webhooks/github",
            content=payload,
            headers={
                "X-Hub-Signature-256": env_sig,
                "X-GitHub-Delivery": "d-env-1",
                "X-GitHub-Event": "issues",
            },
        )
        assert unlinked.status_code == 200
        assert unlinked.json() == {"status": "ignored_unlinked"}

        # 3. Configure GitHub App in UI -> github_app flips to configured=True & DB webhook secret works
        gh_res = await client.put(
            "/api/v1/settings/github",
            json={
                "github_app_id": "555111",
                "github_app_slug": "ui-bot",
                "github_private_key_pem": "-----BEGIN RSA PRIVATE KEY-----\nUIKEY\n-----END RSA PRIVATE KEY-----",
                "github_webhook_secret": "ui-webhook-secret",
            },
        )
        assert gh_res.status_code == 200
        st2 = (await client.get("/api/v1/setup/status")).json()
        items2 = {item["key"]: item for item in st2["items"]}
        assert items2["github_app"]["configured"] is True
        assert "ui-bot" in items2["github_app"]["detail"]
        assert items2["llm_provider"]["configured"] is False

        # Webhook signed with DB-stored UI secret passes signature check (reaches 422 payload validation)
        ui_sig = "sha256=" + hmac.new(b"ui-webhook-secret", payload, hashlib.sha256).hexdigest()
        wh_ok = await client.post(
            "/webhooks/github",
            content=payload,
            headers={
                "X-Hub-Signature-256": ui_sig,
                "X-GitHub-Delivery": "d-ui-1",
                "X-GitHub-Event": "issues",
            },
        )
        assert wh_ok.status_code == 422

        # 4. Configure LLM key in UI -> llm_provider flips to configured=True
        llm_res = await client.put(
            "/api/v1/settings/llm",
            json={
                "llm_mode": "byok",
                "default_model": "openai/gpt-4o-mini",
                "openai_api_key": "sk-ui-configured-1234567890",
            },
        )
        assert llm_res.status_code == 200
        st3 = (await client.get("/api/v1/setup/status")).json()
        items3 = {item["key"]: item for item in st3["items"]}
        assert items3["github_app"]["configured"] is True
        assert items3["llm_provider"]["configured"] is True
        assert items3["llm_provider"]["detail"] == "openai/gpt-4o-mini"
