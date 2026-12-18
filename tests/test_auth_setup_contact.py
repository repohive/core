import json

import httpx
from repohive_api.app import create_app
from repohive_api.runtime import ApiDependencies, MemoryStarter
from repohive_api.settings import ApiSettings
from repohive_db import WorkspaceSettings


async def _make_app(tmp_path, *, github_http=None, repo_access=None):
    starter = MemoryStarter()
    app = create_app(
        ApiSettings(
            database_url=f"sqlite+aiosqlite:///{tmp_path}/auth.db",
            temporal_host=None,
            github_webhook_secret="test-secret",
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
    assert ldata["pr_url"] is not None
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
