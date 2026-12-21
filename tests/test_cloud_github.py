import asyncio
import hashlib
import hmac
import json
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from repohive_api.app import create_app
from repohive_api.runtime import ApiDependencies
from repohive_api.security import sign_state, verify_state
from repohive_api.settings import ApiSettings
from repohive_db import GithubInstallation, Repository
from repohive_db.github_app import signing_credentials
from repohive_worker.settings import WorkerSettings
from sqlalchemy import select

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
        self.issuers = []
        self.pages = []
        self.fail_page = None
        self.repos = [
            dict(id=i, full_name=f"org/repo-{i}", private=False, default_branch="main")
            for i in range(1, 102)
        ]

    def handle(self, req):
        auth = req.headers["Authorization"].removeprefix("Bearer ")
        if req.url.path.startswith("/app/installations/"):
            self.issuers.append(
                jwt.decode(auth, self.key.public_key(), algorithms=["RS256"])["iss"]
            )
            if req.url.path.endswith("/access_tokens"):
                assert req.method == "POST"
                assert json.loads(req.content) == {"permissions": {"metadata": "read"}}
                return httpx.Response(201, json={"token": "installation-token"})
            return httpx.Response(
                200, json={"account": {"login": "org"}, "permissions": {"issues": "write"}}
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
    params = {"installation_id": 75, "state": state}
    api.cookies.clear()
    redirect(await api.get(CALLBACK, params=params), "github_installed=1&repos=101")
    assert gh.pages == [1, 2] and gh.issuers == ["100", "100"]

    async with app.state.db.tenant_session(tid) as s:
        repo = await s.scalar(
            select(Repository).where(Repository.tenant_id == tid, Repository.github_id == 1)
        )
        assert repo.enabled
        repo.enabled = False
    gh.repos[0].update(full_name="org/renamed", private=True, default_branch="trunk")
    redirect(await api.get(CALLBACK, params=params), "github_installed=1&repos=101")

    other = await signup(api)
    redirect(
        await api.get(CALLBACK, params={"installation_id": 75}), "github_error=installation_in_use"
    )
    assert (await api.get(STATUS)).json()["github_installations"] == []
    assert (await api.post(SYNC)).json() == {"installations": 0, "synced_repos": 0}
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


async def test_cookie_fallback_and_effective_sync_credentials(cloud):
    api, gh, app = cloud
    tid = await signup(api)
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
    assert install == dict(id=install["id"], github_id=75, account_login="org", suspended_at=None)
    gh.repos.append(dict(id=102, full_name="org/new", private=True, default_branch="trunk"))
    assert (await api.post(SYNC)).json() == {"installations": 1, "synced_repos": 102}
    repos = (await api.get("/api/v1/repos")).json()
    assert next(repo["enabled"] for repo in repos if repo["github_id"] == 102)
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
    params = {"installation_id": 80}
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
    states = []
    for _ in range(2):
        tid = await signup(api)
        states.append(sign_state(secret, {"kind": "github_install", "tenant_id": str(tid)}))
    api.cookies.clear()
    responses = await asyncio.gather(
        *(api.get(CALLBACK, params={"installation_id": 234, "state": state}) for state in states)
    )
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
    await api.get(CALLBACK, params={"installation_id": 111})
    await signup(api)
    await api.get(CALLBACK, params={"installation_id": 222})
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
