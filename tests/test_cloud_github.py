import asyncio
import hashlib
import hmac
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr
from repohive_api.app import create_app
from repohive_api.runtime import ApiDependencies
from repohive_api.security import sign_state, verify_state
from repohive_api.settings import ApiSettings
from repohive_contracts import Plan
from repohive_db import GithubInstallation, Repository, Tenant, TenantMembership, WorkspaceSettings
from repohive_db.github_app import signing_credentials
from repohive_worker.settings import WorkerSettings
from sqlalchemy import delete, select

CALLBACK = "/api/v1/github/install/callback"
STATUS = "/api/v1/setup/status"
SYNC = "/api/v1/setup/github-sync"


@pytest.mark.parametrize("cls", [ApiSettings, WorkerSettings])
def test_github_key_sources(monkeypatch, tmp_path, cls):
    pem = "first line\nsecond line\n"
    path = tmp_path / "app.pem"
    path.write_text("file key")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY_PATH", str(path))
    for inline in (pem, pem.replace("\n", r"\n")):
        monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", inline)
        assert cls().github_app_private_key.get_secret_value() == pem
    monkeypatch.delenv("GITHUB_APP_PRIVATE_KEY")
    assert cls().github_app_private_key.get_secret_value() == "file key"


class GitHub:
    def __init__(self):
        self.key = rsa.generate_private_key(65537, 2048)
        self.pem = self.key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        self.account = {"login": "org", "type": "Organization"}
        self.installations = [75, 76, 77, 80, 111, 222, 234]
        self.user_pages = []
        self.exchanges = []
        self.unavailable_installations = set()
        self.issuers = []
        self.pages = []
        self.fail_page = None
        self.repos = [
            dict(id=i, full_name=f"org/repo-{i}", private=False, default_branch="main")
            for i in range(1, 102)
        ]

    def handle(self, req):
        if req.url.path == "/login/oauth/access_token":
            assert req.url.host == "github.com" and req.method == "POST"
            data = json.loads(req.content)
            self.exchanges.append(data)
            if data["code"] == "expired":
                return httpx.Response(200, json={"error": "bad_verification_code"})
            return httpx.Response(200, json={"access_token": "user-token"})
        assert req.url.host == "api.github.com"
        auth = req.headers["Authorization"].removeprefix("Bearer ")
        if req.url.path == "/user/installations":
            assert auth == "user-token" and req.url.params["per_page"] == "100"
            page = int(req.url.params["page"])
            self.user_pages.append(page)
            ids = self.installations[(page - 1) * 100 : page * 100]
            return httpx.Response(200, json={"installations": [{"id": i} for i in ids]})
        if req.url.path == "/user":
            assert auth == "user-token"
            return httpx.Response(200, json={"login": "Owner", "email": "owner@example.org"})
        if req.url.path.startswith("/app/installations/"):
            self.issuers.append(
                jwt.decode(auth, self.key.public_key(), algorithms=["RS256"])["iss"]
            )
            if req.url.path.endswith("/access_tokens"):
                assert req.method == "POST"
                assert json.loads(req.content) == {"permissions": {"metadata": "read"}}
                return httpx.Response(201, json={"token": "installation-token"})
            if int(req.url.path.rsplit("/", 1)[1]) in self.unavailable_installations:
                return httpx.Response(404)
            return httpx.Response(
                200, json={"account": self.account, "permissions": {"issues": "write"}}
            )
        assert auth == "installation-token"
        assert req.url.path == "/installation/repositories"
        assert req.url.params["per_page"] == "100"
        page = int(req.url.params["page"])
        self.pages.append(page)
        if page == self.fail_page:
            return httpx.Response(503)
        start = (page - 1) * 100
        return httpx.Response(200, json={"repositories": self.repos[start : start + 100]})


@pytest.fixture
async def cloud(tmp_path):
    gh = GitHub()
    settings = ApiSettings(
        database_url=f"sqlite+aiosqlite:///{tmp_path}/cloud.db",
        temporal_host=None,
        github_app_id="100",
        github_app_private_key=gh.pem,
        github_webhook_secret="cloud-secret",
        github_app_slug="cloud-bot",
        github_app_client_id="install-client",
        github_app_client_secret="install-fixture",
        github_oauth_client_id="login-client",
        github_oauth_client_secret="login-fixture",
        api_public_url="https://api.example",
        dashboard_url="https://dashboard.example",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(gh.handle)) as github_http:
        app = create_app(settings, ApiDependencies(github_http_client=github_http))
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                base_url="https://test", transport=httpx.ASGITransport(app=app)
            ) as api,
        ):
            yield api, gh, app


async def signup(api):
    response = await api.post(
        "/api/v1/auth/signup",
        json={
            "email": f"{uuid4()}@example.org",
            "password": "test-password",
            "name": "Owner",
        },
    )
    assert response.status_code == 201
    return UUID(response.json()["tenant"]["id"])


def redirect(response, query):
    assert response.status_code == 302
    assert response.headers["location"] == f"https://dashboard.example/dashboard/setup?{query}"


async def github_login(api, **params):
    response = await api.get("/api/v1/auth/github/start", params=params)
    state = parse_qs(urlsplit(response.headers["location"]).query)["state"][0]
    response = await api.get(
        "/api/v1/auth/github/callback", params={"code": "login", "state": state}
    )
    assert response.status_code == 302
    return response


async def test_no_code_requires_session_and_personal_github_identity(cloud):
    api, gh, _ = cloud
    await signup(api)
    status = (await api.get(STATUS)).json()
    state = parse_qs(urlsplit(status["github_install_url"]).query)["state"][0]
    params = {"installation_id": 75, "state": state}
    gh.account = {"login": "owner", "type": "User"}
    redirect(await api.get(CALLBACK, params=params), "github_error=github_login_required")
    api.cookies.clear()
    redirect(await api.get(CALLBACK, params=params), "github_error=missing_session")
    await github_login(api)
    params = {"installation_id": 75}
    gh.account["type"] = "Organization"
    redirect(await api.get(CALLBACK, params=params), "github_error=install_oauth_required")
    gh.account = {"login": "another-owner", "type": "User"}
    redirect(await api.get(CALLBACK, params=params), "github_error=installation_access_denied")
    assert not gh.pages
    assert (await api.get(STATUS)).json()["github_installations"] == []


@pytest.mark.parametrize("fallback", [False, True])
async def test_install_oauth_credentials_and_pagination(cloud, fallback):
    api, gh, app = cloud
    if fallback:
        app.state.settings.github_app_client_id = ""
        app.state.settings.github_app_client_secret = SecretStr("")
    await signup(api)
    gh.installations = list(range(1, 102))
    gh.repos = []
    params = {"installation_id": 102, "code": "authorized"}
    redirect(await api.get(CALLBACK, params=params), "github_error=installation_access_denied")
    assert (await api.get(STATUS)).json()["github_installations"] == []
    assert gh.user_pages == [1, 2] and not gh.pages
    params["installation_id"] = 101
    redirect(await api.get(CALLBACK, params=params), "github_installed=1&repos=0")
    assert gh.user_pages == [1, 2, 1, 2]
    prefix = "login" if fallback else "install"
    assert (
        gh.exchanges
        == [
            {
                "code": "authorized",
                "client_id": f"{prefix}-client",
                "client_secret": f"{prefix}-fixture",
                "redirect_uri": "https://api.example" + CALLBACK,
            }
        ]
        * 2
    )


async def test_invalid_oauth_code_never_falls_back_to_account_login(cloud):
    api, gh, app = cloud
    await github_login(api)
    gh.account = {"login": "Owner", "type": "User"}
    params = {"installation_id": 75, "code": "expired"}
    redirect(await api.get(CALLBACK, params=params), "github_error=install_oauth_failed")
    app.state.settings.github_app_client_secret = SecretStr("")
    redirect(await api.get(CALLBACK, params=params), "github_error=install_oauth_unconfigured")
    assert not gh.pages and not gh.user_pages
    assert (await api.get(STATUS)).json()["github_installations"] == []


async def test_login_return_destinations(cloud):
    api, _, app = cloud
    dashboard = app.state.settings.dashboard_url
    admin = "https://admin.example"
    app.state.settings.cors_origins = [admin]
    for path, expected in [
        ("/dashboard/settings?tab=github#app", dashboard + "/dashboard/settings?tab=github#app"),
        ("/dashboard/runs?tag=a%2Fb&tag=c%26d", dashboard + "/dashboard/runs?tag=a%2Fb&tag=c%26d"),
        (admin + "/admin/audit?page=2", admin + "/admin/audit?page=2"),
        (admin + "/login?r=/admin", admin + "/admin"),
        (dashboard + "/signup", dashboard + "/dashboard"),
        (dashboard + "/welcome", dashboard + "/welcome"),
        (admin + "/tenants?q=demo", admin + "/tenants?q=demo"),
        ("https://ADMIN.example:443/a", admin + "/a"),
    ]:
        assert (await github_login(api, return_to=path)).headers["location"] == expected

    for invalid in [
        "/login?r=/dashboard",
        "/signup/?plan=pro",
        "/%6cogin",
        "/dashboard/../login",
        "/dashboard/%2e%2e/signup",
        "/api/v1/auth/github/start",
        "//elsewhere.example",
        "///elsewhere.example",
        r"/\elsewhere.example",
        "/%5celsewhere.example",
        "/%2felsewhere.example",
        "https://elsewhere.example/",
        "https://admin.example.elsewhere.example",
        "https://admin.example@elsewhere.example",
        "https://elsewhere.example@admin.example",
        "https://admin.example:444",
        "http://admin.example",
        "https://[invalid",
        "javascript:alert(1)",
        "https:\n//admin.example",
        " dashboard",
        "relative",
    ]:
        assert (await github_login(api, return_to=invalid)).headers[
            "location"
        ] == dashboard + "/dashboard"
    assert (await github_login(api, next_path="/legacy")).headers[
        "location"
    ] == dashboard + "/legacy"


async def test_shared_cookie_login_and_logout(cloud):
    api, _, app = cloud
    api.base_url = "https://platform.example.org"
    settings = app.state.settings
    settings.dashboard_url = str(api.base_url).rstrip("/")
    settings.auth_cookie_domain = ".example.org"
    admin = "https://admin.example.org"
    settings.cors_origins = [admin]
    login = await github_login(api, return_to=admin + "/tenants")
    assert login.headers["location"] == admin + "/tenants"
    assert (await api.get(admin + "/api/v1/auth/me")).status_code == 200
    logout = await api.post(admin + "/api/v1/auth/logout")
    for response in (login, logout):
        cookie = response.headers["set-cookie"].lower()
        assert all(
            flag in cookie
            for flag in ("domain=.example.org", "path=/", "httponly", "secure", "samesite=lax")
        )
    assert "max-age=0" in logout.headers["set-cookie"].lower()
    assert "repohive_session" not in api.cookies
    assert (await api.get("/api/v1/auth/me")).status_code == 401
    settings.auth_cookie_domain = None
    assert "domain=" not in (await github_login(api)).headers["set-cookie"].lower()
    assert (await api.get(admin + "/api/v1/auth/me")).status_code == 401


async def test_install_status_sync_and_cross_tenant_conflict(cloud):
    api, gh, app = cloud
    tid = await signup(api)
    status = (await api.get(STATUS)).json()
    assert status["api_public_url"] == "https://api.example"
    assert status["self_hosted"] is False and status["cloud_github_app_configured"] is True
    assert status["github_installations"] == [] and status["connected_repo_count"] == 0
    assert not status["github_configured"] and not status["github_connected"]
    url = urlsplit(status["github_install_url"])
    assert (url.scheme, url.netloc, url.path) == (
        "https",
        "github.com",
        "/apps/cloud-bot/installations/new",
    )
    state = parse_qs(url.query)["state"][0]
    assert verify_state(app.state.settings.repohive_secret_key.get_secret_value(), state) == {
        "tenant_id": str(tid),
        "kind": "github_install",
    }
    params = {"installation_id": 75, "state": state, "code": "authorized"}
    redirect(await api.get(CALLBACK, params=params), "github_installed=1&repos=101")
    assert gh.pages == [1, 2] and gh.issuers == ["100", "100"]

    async with app.state.db.tenant_session(tid) as s:
        repo = await s.scalar(
            select(Repository).where(Repository.tenant_id == tid, Repository.github_id == 1)
        )
        assert not repo.enabled
        first_id = repo.id
    known = next(repo for repo in (await api.get('/api/v1/repos')).json() if repo['id'] == str(first_id))
    body = {k: v for k, v in known.items() if k not in {'id', 'tenant_id'}}
    assert (await api.post('/api/v1/repos', json=body | {'enabled': True})).status_code == 200
    assert (await api.patch(f'/api/v1/repos/{first_id}/activation', json={'enabled': False})).status_code == 200
    gh.repos[0].update(full_name="org/renamed", private=True, default_branch="trunk")
    redirect(await api.get(CALLBACK, params=params), "github_installed=1&repos=101")

    other = await signup(api)
    redirect(await api.get(CALLBACK, params=params), "github_error=workspace_mismatch")
    redirect(
        await api.get(CALLBACK, params={"installation_id": 75, "code": "authorized"}),
        "github_error=installation_in_use",
    )
    assert (await api.get(STATUS)).json()["github_installations"] == []
    assert (await api.post(SYNC, json={"installation_id": 75})).json() == {
        "installations": 0,
        "synced_repos": 0,
    }
    async with app.state.db.tenant_session(tid) as s:
        repo = await s.scalar(
            select(Repository).where(Repository.tenant_id == tid, Repository.github_id == 1)
        )
        assert (repo.enabled, repo.full_name, repo.is_private, repo.default_branch) == (
            False,
            "org/renamed",
            True,
            "trunk",
        )
    assert await signing_credentials(
        app.state.db, WorkerSettings(github_app_id="100", github_app_private_key=gh.pem), other
    ) == ("100", gh.pem)



async def test_org_discovery_shared_quota_and_explicit_legacy_remediation(cloud, monkeypatch):
    api, gh, app = cloud
    tid = await signup(api)
    redirect(await api.get(CALLBACK, params={"installation_id": 75, "code": "authorized"}),
             "github_installed=1&repos=101")
    gh.repos = [
        dict(id=i, full_name=f"second/repo-{i}", private=i == 204, default_branch="main")
        for i in range(201, 205)
    ]
    redirect(await api.get(CALLBACK, params={"installation_id": 76, "code": "authorized"}),
             "github_installed=1&repos=4")
    repos = {r["github_id"]: r for r in (await api.get("/api/v1/repos")).json()}
    assert len(repos) == 105 and not any(r["enabled"] for r in repos.values())
    status = (await api.get(STATUS)).json()
    assert status["repos_total"] == 105 and status["repos_activated"] == 0

    configured = []

    def offline_access(installation, repo):
        configured.append((installation.github_id, repo.github_id))
        raise ValueError("Offline fixture: no GitHub writes available")

    monkeypatch.setattr(app.state, "access", offline_access)

    async def activate(r, *, preview=False):
        return await api.post(
            f"/api/v1/repos/{r['id']}/deploy-bots", json={"dry_run": preview, "agents": ["triage"]}
        )

    async def disable(r):
        return await api.patch(f"/api/v1/repos/{r['id']}/activation", json={"enabled": False})

    assert (await activate(repos[203], preview=True)).json()["status"] == "preview"
    assert configured == []
    chosen = [repos[i] for i in (1, 201, 202)]
    outcomes = await asyncio.gather(*(activate(repo) for repo in chosen))
    assert sorted(r.status_code for r in outcomes) == [200, 200, 409]
    rejected, = [r for r in outcomes if r.status_code == 409]
    assert rejected.json()["detail"] | {"message": None} == {
        "code": "repo_limit_reached", "plan": "FREE", "max_repos": 2, "active_repos": 2,
        "message": None,
    }
    assert len(configured) == 2
    enabled = [r for r, result in zip(chosen, outcomes, strict=True) if result.status_code == 200]
    rejected_repo, = [r for r, result in zip(chosen, outcomes, strict=True) if result.status_code == 409]
    await api.post(f"/api/v1/repos/{enabled[0]['id']}/pause", json={"reason": "Testing pause"})
    assert (await activate(rejected_repo)).status_code == 409
    assert (await api.get(STATUS)).json()["repos_activated"] == 2
    assert (await api.get("/api/v1/entitlements")).json()["usage"]["repos_count"] == 2
    assert len(configured) == 2

    # Simulate only the pre-fix legacy state in this isolated fixture.
    async with app.state.db.tenant_session(tid) as s:
        old = await s.get(Repository, UUID(rejected_repo["id"]))
        old.enabled = True
    assert (await api.get(STATUS)).json()["repos_activated"] == 3
    assert (await activate(enabled[0])).status_code == 409
    assert len(configured) == 2
    assert (await disable(enabled[0])).json()["enabled"] is False
    assert (await disable(enabled[0])).json()["enabled"] is False
    assert (await api.patch(
        f"/api/v1/repos/{enabled[0]['id']}/activation", json={"enabled": True}
    )).status_code == 422
    assert (await activate(repos[203])).status_code == 409
    assert (await disable(enabled[1])).json()["enabled"] is False
    private = await activate(repos[204])
    assert private.status_code == 403
    assert private.json()["detail"]["code"] == "private_repository_plan_required"
    assert (await activate(repos[203])).status_code == 200

    # Upgrading changes the authoritative ceiling and the private policy;
    # no database read selects a different active set.
    async with app.state.db.tenant_session(tid) as s:
        tenant = await s.get(Tenant, tid)
        tenant.plan = Plan.PRO
    assert (await activate(repos[204])).status_code == 200
    assert (await api.get("/api/v1/entitlements")).json()["usage"]["repos_count"] == 3
    assert (await api.get("/api/v1/entitlements")).json()["limits"]["max_repos"] == 10

    async with app.state.db.tenant_session(tid) as s:
        member = await s.scalar(select(TenantMembership).where(TenantMembership.tenant_id == tid))
        member.role = "viewer"
    assert (await disable(repos[203])).status_code == 403
    assert (await activate(enabled[0])).status_code == 403
    before = len(configured)
    other = await signup(api)
    assert other != tid
    assert (await disable(repos[203])).status_code == 404
    assert (await api.get("/api/v1/repos")).json() == []
    assert len(configured) == before



async def test_viewer_cannot_change_repo_installation_or_pause_state(cloud):
    api, gh, app = cloud
    tid = await signup(api)
    redirect(await api.get(CALLBACK, params={"installation_id": 75, "code": "authorized"}),
             "github_installed=1&repos=101")
    repo = (await api.get("/api/v1/repos")).json()[0]
    async with app.state.db.tenant_session(tid) as s:
        member = await s.scalar(select(TenantMembership).where(TenantMembership.tenant_id == tid))
        member.role = "viewer"
    before = (len(gh.pages), len(gh.issuers), len(gh.exchanges))
    denied = await api.post(SYNC)
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "repo_manage_required"
    assert (await api.post(f"/api/v1/repos/{repo['id']}/pause", json={"reason": "No"})).status_code == 403
    assert (await api.post(f"/api/v1/repos/{repo['id']}/resume")).status_code == 403
    assert (await api.post("/api/v1/setup/github-manifest", json={})).status_code == 403
    assert (await api.put("/api/v1/settings/github", json={"github_app_id": "42"})).status_code == 403
    redirect(await api.get(CALLBACK, params={"installation_id": 76, "code": "authorized"}),
             "github_error=repo_manage_required")
    assert before == (len(gh.pages), len(gh.issuers), len(gh.exchanges))
    assert len((await api.get(STATUS)).json()["github_installations"]) == 1
    assert not (await api.get("/api/v1/repos")).json()[0]["paused"]
    async with app.state.db.tenant_session(tid) as s:
        await s.execute(delete(TenantMembership).where(TenantMembership.tenant_id == tid))
    me = await api.get("/api/v1/auth/me")
    assert me.status_code == 200 and me.json()["role"] == "member"
    denied = await api.patch(f"/api/v1/repos/{repo['id']}/activation", json={"enabled": False})
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "repo_manage_required"


@pytest.mark.parametrize("timing", ["legacy_state", "before_conversion", "after_conversion"])
async def test_custom_manifest_requires_current_scoped_manager(cloud, monkeypatch, timing):
    api, _, app = cloud
    tid = await signup(api)
    initial = await api.post("/api/v1/setup/github-manifest", json={})
    assert initial.status_code == 200
    state = initial.json()["state"]

    async def demote():
        async with app.state.db.tenant_session(tid) as s:
            member = await s.scalar(select(TenantMembership).where(TenantMembership.tenant_id == tid))
            member.role = "viewer"

    if timing == "legacy_state":
        state = sign_state(
            app.state.settings.repohive_secret_key.get_secret_value(),
            {"tenant_id": str(tid), "kind": "github_manifest"},
        )
    elif timing == "before_conversion":
        await demote()

    remote = []

    async def convert(request):
        remote.append(request.url.path)
        assert timing == "after_conversion"
        await demote()  # Current role changed after read preflight, before saving.
        return httpx.Response(201, json={"id": 777, "slug": "fixture-app"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(convert)) as client:
        monkeypatch.setattr(app.state, "github_http", client)
        response = await api.get(
            "/api/v1/setup/github-manifest/callback", params={"code": "fixture", "state": state}
        )
    assert response.status_code == (400 if timing == "legacy_state" else 403)
    if timing == "legacy_state":
        assert "Restart GitHub App setup" in response.json()["detail"]
    else:
        assert response.json()["detail"]["code"] == "repo_manage_required"
    assert remote == (["/app-manifests/fixture/conversions"] if timing == "after_conversion" else [])
    async with app.state.db.tenant_session(tid) as s:
        settings = await s.get(WorkspaceSettings, tid)
        assert settings.github_app_id is None and settings.github_private_key_enc is None


async def test_production_signup_does_not_activate_demo_repositories(cloud):
    api, _, app = cloud
    app.state.settings.repohive_env = "production"
    app.state.settings.seed_demo_data = True
    await signup(api)
    assert (await api.get("/api/v1/repos")).json() == []
    assert (await api.get(STATUS)).json()["repos_activated"] == 0


@pytest.mark.parametrize("status,body", [
    (422, {"message": "Fixture: ref not confirmed"}),
    (202, {"ref": "refs/heads/repohive/setup-agents", "object": {"type": "commit", "sha": "a" * 40}}),
    (204, None),
    (201, {"ref": "refs/heads/other", "object": {"type": "commit", "sha": "a" * 40}}),
    (201, {"ref": "refs/heads/repohive/setup-agents", "object": {"type": "commit", "sha": "b" * 40}}),
])
async def test_ambiguous_setup_ref_keeps_one_local_slot_without_further_writes(
    cloud, monkeypatch, status, body
):
    api, _, app = cloud
    await signup(api)
    redirect(await api.get(CALLBACK, params={"installation_id": 75, "code": "authorized"}),
             "github_installed=1&repos=101")
    repo = (await api.get("/api/v1/repos")).json()[0]
    writes = []

    async def get(*_, **__):
        return {"commit": {"sha": "a" * 40}}

    async def headers(**_):
        return {}

    def ambiguous_ref(request):
        writes.append((request.method, request.url.path))
        assert request.method == "POST" and request.url.path.endswith("/git/refs")
        return httpx.Response(status, json=body) if body is not None else httpx.Response(status)

    async with httpx.AsyncClient(transport=httpx.MockTransport(ambiguous_ref)) as client:
        access = SimpleNamespace(get=get, headers=headers, client=client, prefix="https://api.github.com/repo")
        monkeypatch.setattr(app.state, "access", lambda *_: access)
        response = await api.post(
            f"/api/v1/repos/{repo['id']}/deploy-bots", json={"dry_run": False, "agents": ["triage"]}
        )
    assert response.status_code == 200, response.text
    value = response.json()
    assert value["status"] == "configured_locally" and value["pr_url"] is None
    assert "GitHub setup PR was not confirmed" in value["message"] and "Activated" not in value["message"]
    assert writes == [("POST", "/repo/git/refs")]
    repos = (await api.get("/api/v1/repos")).json()
    assert [r["id"] for r in repos if r["enabled"]] == [repo["id"]]
    assert (await api.get(STATUS)).json()["repos_activated"] == 1



@pytest.mark.parametrize("status,body", [
    (201, {}),
    (201, {"html_url": "https://github.com/another/repo/pull/17"}),
    (201, {"html_url": "https://github.com/org/repo-1/pulls"}),
    (201, {"html_url": "https://github.com/org/repo-1/pull/17", "number": 18}),
    (202, {"html_url": "https://github.com/org/repo-1/pull/17"}),
])
async def test_unconfirmed_setup_pr_has_no_fallback_authority(cloud, monkeypatch, status, body):
    api, _, app = cloud
    await signup(api)
    redirect(await api.get(CALLBACK, params={"installation_id": 75, "code": "authorized"}),
             "github_installed=1&repos=101")
    repo = next(row for row in (await api.get("/api/v1/repos")).json() if row["github_id"] == 1)
    writes = []

    async def get(*_, **__):
        return {"commit": {"sha": "a" * 40}}

    async def headers(**_):
        return {}

    def remote(request):
        path = request.url.path
        writes.append((request.method, path))
        if path == "/repo/git/refs":
            return httpx.Response(201, json={
                "ref": "refs/heads/repohive/setup-agents", "object": {"type": "commit", "sha": "a" * 40},
            })
        if path.startswith("/repo/contents/"):
            return httpx.Response(201, json={"content": {}})
        assert path == "/repo/pulls"
        return httpx.Response(status, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(remote)) as client:
        access = SimpleNamespace(get=get, headers=headers, client=client, prefix="https://api.github.com/repo")
        monkeypatch.setattr(app.state, "access", lambda *_: access)
        response = await api.post(
            f"/api/v1/repos/{repo['id']}/deploy-bots", json={"dry_run": False, "agents": ["triage"]}
        )
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "configured_locally" and result["pr_url"] is None
    assert writes.count(("POST", "/repo/pulls")) == 1 and writes[-1] == ("POST", "/repo/pulls")
    assert (await api.get(STATUS)).json()["repos_activated"] == 1


async def test_cookie_fallback_and_effective_sync_credentials(cloud):
    api, gh, app = cloud
    await github_login(api)
    tid = UUID((await api.get("/api/v1/auth/me")).json()["tenant"]["id"])
    gh.account = {"login": "OWNER", "type": "User"}
    secret = app.state.settings.repohive_secret_key.get_secret_value()
    for state in (
        None,
        "bad",
        "bad.é",
        sign_state(secret, {"kind": "github_manifest", "tenant_id": str(uuid4())}),
    ):
        params = {"installation_id": 75}
        if state is not None:
            params["state"] = state
        redirect(await api.get(CALLBACK, params=params), "github_installed=1&repos=101")
    status = (await api.get(STATUS)).json()
    assert status["connected_repo_count"] == 101
    assert status["github_configured"] and status["github_connected"]
    (install,) = status["github_installations"]
    assert install == dict(id=install["id"], github_id=75, account_login="OWNER", suspended_at=None)
    gh.repos.append(dict(id=102, full_name="org/new", private=True, default_branch="trunk"))
    assert (await api.post(SYNC)).json() == {"installations": 1, "synced_repos": 102}
    repos = (await api.get("/api/v1/repos")).json()
    assert not next(repo["enabled"] for repo in repos if repo["github_id"] == 102)
    async with app.state.db.tenant_session(tid) as s:
        row = await s.get(GithubInstallation, UUID(install["id"]))
        row.suspended_at = datetime.now(UTC)
    assert not (await api.get(STATUS)).json()["github_configured"]
    assert (await api.post(SYNC)).json() == {"installations": 0, "synced_repos": 0}

    await api.put(
        "/api/v1/settings/github", json={"github_app_id": "42", "github_private_key_pem": gh.pem}
    )
    assert not (await api.get(STATUS)).json()["github_configured"]
    await api.put("/api/v1/settings/github", json={"github_webhook_secret": "local-hook"})
    assert (await api.get(STATUS)).json()["github_configured"]
    gh.repos = gh.repos[:1]
    redirect(await api.get(CALLBACK, params={"installation_id": 76}), "github_installed=1&repos=1")
    assert gh.issuers[-2:] == ["100", "100"]
    assert (await api.post(SYNC)).json() == {"installations": 1, "synced_repos": 1}
    assert gh.issuers[-1] == "42"
    redirect(await api.get(CALLBACK, params={"installation_id": 77}), "github_installed=1&repos=1")
    assert (await api.post(SYNC)).json() == {"installations": 2, "synced_repos": 2}
    assert await signing_credentials(app.state.db, WorkerSettings(), tid) == ("42", gh.pem.strip())


async def test_callback_errors_and_atomicity(cloud):
    api, gh, _ = cloud
    params = {"installation_id": 80, "code": "authorized"}
    redirect(await api.get(CALLBACK, params=params), "github_error=missing_session")
    redirect(
        await api.get(CALLBACK, params=params | {"setup_action": "request"}),
        "github_error=pending_approval",
    )
    assert (await api.post(SYNC)).status_code == 401
    await signup(api)
    cookie = api.cookies["repohive_session"]
    await api.post("/api/v1/auth/logout")
    api.cookies.set("repohive_session", cookie)
    redirect(await api.get(CALLBACK, params=params), "github_error=missing_session")
    assert not gh.issuers
    api.cookies.clear()
    await signup(api)
    gh.fail_page = 2
    redirect(await api.get(CALLBACK, params=params), "github_error=github_api")
    status = (await api.get(STATUS)).json()
    assert status["github_installations"] == [] and not status["connected_repo_count"]


async def test_simultaneous_install_claims(cloud):
    api, gh, app = cloud
    gh.repos = []
    secret = app.state.settings.repohive_secret_key.get_secret_value()
    requests = []
    for _ in range(2):
        tid = await signup(api)
        state = sign_state(secret, {"kind": "github_install", "tenant_id": str(tid)})
        requests.append(
            api.build_request(
                "GET",
                CALLBACK,
                params={"installation_id": 234, "code": "authorized", "state": state},
            )
        )
    api.cookies.clear()
    responses = await asyncio.gather(*(api.send(req) for req in requests))
    assert all(r.status_code == 302 for r in responses)
    assert {urlsplit(r.headers["location"]).query for r in responses} == {
        "github_installed=1&repos=0",
        "github_error=installation_in_use",
    }


async def hook(api, name, event, secret, delivery=None):
    body = json.dumps(event).encode()
    sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return await api.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-Hub-Signature-256": "sha256=" + sig,
            "X-GitHub-Event": name,
            "X-GitHub-Delivery": delivery or str(uuid4()),
        },
    )


async def test_webhook_routes_by_link_and_keeps_workspace_fallback(cloud):
    api, gh, _ = cloud
    await signup(api)
    gh.repos = []
    await api.get(CALLBACK, params={"installation_id": 111, "code": "authorized"})
    await signup(api)
    await api.get(CALLBACK, params={"installation_id": 222, "code": "authorized"})
    await api.put("/api/v1/settings/github", json={"github_webhook_secret": "workspace-hook"})
    session = api.cookies["repohive_session"]
    api.cookies.clear()
    for event, name in [
        ({"installation": {"id": 333}}, "installation"),
        ({"installation": {"id": 333}}, "installation_repositories"),
        ({}, "ping"),
    ]:
        result = await hook(api, name, event, "cloud-secret")
        assert result.status_code == 200 and result.json() == {"status": "ignored_unlinked"}
    actor = {"id": 9, "type": "User", "login": "owner"}
    event = {
        "action": "suspend",
        "sender": actor,
        "installation": {"id": 222, "account": actor, "permissions": {}},
    }
    assert (await hook(api, "installation", event, "cloud-secret", "one")).json() == {
        "status": "synced"
    }
    assert (await hook(api, "installation", event, "cloud-secret", "one")).json() == {
        "status": "duplicate"
    }
    api.cookies.set("repohive_session", session)
    assert (await api.get(STATUS)).json()["github_installations"][0]["suspended_at"]
    event["action"] = "unsuspend"
    assert (await hook(api, "installation", event, "workspace-hook")).json() == {"status": "synced"}
    assert (await api.get(STATUS)).json()["github_installations"][0]["suspended_at"] is None
    assert (await hook(api, "installation", event, "wrong")).status_code == 401


async def test_workspace_webhook_requires_own_app_to_introduce_installation(cloud):
    api, gh, _ = cloud
    await signup(api)
    actor = {"id": 9, "type": "User", "login": "owner"}
    event = {
        "action": "created",
        "sender": actor,
        "installation": {"id": 75, "account": actor, "permissions": {}},
    }
    await api.put("/api/v1/settings/github", json={"github_webhook_secret": "workspace-hook"})
    assert (await hook(api, "installation", event, "workspace-hook")).json() == {
        "status": "ignored_unlinked"
    }
    await api.put(
        "/api/v1/settings/github", json={"github_app_id": "42", "github_private_key_pem": gh.pem}
    )
    gh.unavailable_installations.add(75)
    assert (await hook(api, "installation", event, "workspace-hook")).json() == {
        "status": "ignored_unlinked"
    }
    assert (await api.post(SYNC)).json() == {"installations": 0, "synced_repos": 0}
    event["installation"]["id"] = 76
    assert (await hook(api, "installation", event, "workspace-hook")).json() == {"status": "synced"}
    assert gh.issuers == ["42", "42"]
    assert [i["github_id"] for i in (await api.get(STATUS)).json()["github_installations"]] == [76]
