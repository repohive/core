import base64
import hashlib
import hmac
import json
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from repohive_api.app import create_app
from repohive_api.runtime import ApiDependencies, MemoryStarter
from repohive_api.settings import ApiSettings
from repohive_contracts.checkout import CloneGrant
from repohive_github import RepoAccess
from repohive_github.auth import InstallationToken

BASE, HEAD = "a" * 40, "b" * 40
ACTOR = {"id": 4, "login": "maintainer", "type": "User"}
INSTALL = {"id": 7, "account": ACTOR, "permissions": {"contents": "read"}}
REPO = {"id": 9, "full_name": "acme/project", "default_branch": "main", "private": False}
ISSUE = {
    "number": 3,
    "title": "Broken build",
    "body": "Check the logs",
    "user": ACTOR,
    "author_association": "MEMBER",
}
PULL = {
    **ISSUE,
    "base": {"sha": BASE, "ref": "main", "repo": REPO},
    "head": {"sha": HEAD, "ref": "topic", "repo": REPO},
}


def pytest_configure(config):
    # LiteLLM otherwise starts a remote pricing refresh during test collection.
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    config.addinivalue_line(
        "markers", "real_completion_review: do not auto-approve independent completion reviews"
    )


class GitHubFixture:
    def __init__(self):
        self.permission = "write"
        self.requests = []
        self.writes = []
        self.grant_revoked = False
        self.branch_sha = None
        self.fail_open_pr = False
        # Rollback simulation: PR number -> state, and live branches.
        self.pulls: dict[int, dict] = {}
        self.branches: set[str] = set()
        self.deleted_branches: list[str] = []
        self.fail_rollback = False
        self.policy = {
            "agents": {
                a: {"enabled": True, "allow": ["**"]}
                for a in ["triage", "fix", "review", "plan", "build"]
            },
            "triggers": {
                "commands": {"/fix": "fix", "/review": "review"},
                "labels": {"fix: run": "fix"},
            },
            "verify": {"commands": ["make test"]},
        }

    async def get(self, installation_id, repository_id, permissions):
        return InstallationToken(
            "fixture",
            datetime.now(UTC) + timedelta(minutes=5),
            repository_id,
            tuple(permissions.items()),
        )

    @asynccontextmanager
    async def clone_grant(self, installation_id, repository_id, full_name):
        assert (installation_id, repository_id, full_name) == (7, 9, "acme/project")
        try:
            yield CloneGrant(
                repository=full_name,
                token="read-only-fixture",
                expires_at=datetime.now(UTC) + timedelta(minutes=4),
            )
        finally:
            self.grant_revoked = True

    def handle(self, req):
        path = req.url.path.removeprefix("/repos/acme/project")
        self.requests.append((req.method, path))
        blobs = {
            ".agents/policy.json": json.dumps(self.policy),
            ".agents/environment.json": '{"timeoutSeconds":120}',
            ".agents/skills/triage.md": "Trusted base instructions",
        }
        if req.method != "GET":
            if req.method == "DELETE" and path.startswith("/git/refs/heads/"):
                branch = path.removeprefix("/git/refs/heads/")
                if branch not in self.branches:
                    return httpx.Response(422, json={"message": "Reference does not exist"})
                self.branches.discard(branch)
                self.deleted_branches.append(branch)
                return httpx.Response(204)
            payload = json.loads(req.content)
            self.writes.append((path, payload))
            if req.method == "POST" and path in {"/git/trees", "/git/commits"}:
                return httpx.Response(201, json={"sha": "c" * 40})
            if req.method == "POST" and path == "/git/refs":
                self.branch_sha = payload["sha"]
                return httpx.Response(
                    201,
                    json={
                        "ref": payload["ref"],
                        "object": {"type": "commit", "sha": payload["sha"]},
                    },
                )
            if req.method == "POST" and path == "/pulls":
                if self.fail_open_pr:
                    return httpx.Response(500, json={"message": "boom"})
                self.pulls[17] = {
                    "number": 17,
                    "state": "open",
                    "merged": False,
                    "html_url": "https://github.com/acme/project/pull/17",
                    "base": {"ref": "main"},
                    "head": {"ref": payload["head"], "repo": {"full_name": "acme/project"}},
                }
                self.branches.add(payload["head"])
                return httpx.Response(
                    201, json={"number": 17, "html_url": "https://github.com/acme/project/pull/17"}
                )
            if path.startswith("/pulls/") and path[7:].isdigit() and req.method == "PATCH":
                if self.fail_rollback:
                    return httpx.Response(500, json={"message": "boom"})
                pr = self.pulls.get(int(path[7:]))
                if pr is None:
                    return httpx.Response(404, json={"message": "Not Found"})
                pr["state"] = payload.get("state", pr["state"])
                return httpx.Response(200, json=pr)
            if req.method == "PUT" and path == "/pulls/3/merge":
                return httpx.Response(200, json={"sha": "d" * 40, "merged": True})
            result = {"id": 1}
        elif path == "/git/ref/heads/main":
            result = {"object": {"sha": BASE}}
        elif path.startswith("/git/ref/heads/repohive/"):
            result = {"object": {"sha": self.branch_sha}}
        elif path == "":
            result = REPO
        elif path == "/branches/main":
            result = {"commit": {"sha": BASE}}
        elif path == "/git/commits/" + BASE:
            result = {"tree": {"sha": "tree"}}
        elif path == "/git/trees/tree":
            result = {
                "truncated": False,
                "tree": [{"path": p, "mode": "100644", "sha": str(i)} for i, p in enumerate(blobs)],
            }
        elif path.startswith("/git/blobs/"):
            body = list(blobs.values())[int(path.rsplit("/", 1)[1])]
            result = {"encoding": "base64", "content": base64.b64encode(body.encode()).decode()}
        elif path.startswith("/collaborators/"):
            result = {"permission": self.permission}
        elif path == "/pulls":
            result = [PULL]
        elif path.startswith("/pulls/") and path[7:].isdigit() and int(path[7:]) in self.pulls:
            result = self.pulls[int(path[7:])]
        elif path == "/pulls/3":
            result = {**PULL, "draft": False, "changed_files": 1}
        elif path == "/pulls/3/files":
            result = [
                {"filename": self.merge_path, "patch": "+new", "additions": 1, "deletions": 0}
            ]
        elif path.endswith("/check-runs"):
            result = {"check_runs": []}
        elif path.endswith("/statuses"):
            result = []
        elif path == "/pulls/3/reviews":
            result = [
                {"state": "APPROVED", "commit_id": HEAD, "user": {"login": "other-maintainer"}}
            ]
        else:
            raise AssertionError(f"Unexpected GitHub request {path}")
        return httpx.Response(200, json=result)


@dataclass
class Platform:
    app: object
    client: httpx.AsyncClient
    github: GitHubFixture
    access: RepoAccess
    starter: MemoryStarter

    async def hook(self, name, data, delivery=None, *, signature=True):
        body = json.dumps(data).encode()
        digest = hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()
        headers = {"X-GitHub-Event": name, "X-GitHub-Delivery": delivery or str(uuid4())}
        if signature is not None:
            headers["X-Hub-Signature-256"] = "sha256=" + digest if signature else "sha256=incorrect"
        return await self.client.post("/webhooks/github", headers=headers, content=body)

    async def install(self):
        r = await self.hook(
            "installation",
            dict(action="created", installation=INSTALL, sender=ACTOR, repositories=[REPO]),
        )
        assert r.json() == {"status": "synced"}
        return (await self.client.get("/api/v1/repos")).json()[0]

    async def register(self):
        repo = await self.install()
        body = {k: v for k, v in repo.items() if k not in {"id", "tenant_id"}}
        r = await self.client.post("/api/v1/repos", json=body | {"enabled": True})
        assert r.status_code == 200
        return r.json()


@pytest.fixture
async def platform(tmp_path):
    gh = GitHubFixture()
    async with httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(gh.handle)
    ) as client:
        access = RepoAccess(client, gh, 7, 9, "acme/project")
        starter = MemoryStarter()
        app = create_app(
            ApiSettings(
                database_url=f"sqlite+aiosqlite:///{tmp_path}/test.db",
                temporal_host=None,
                api_bearer_token="test-token",
                self_hosted=False,
                stripe_api_key="test",
                stripe_webhook_secret="stripe-secret",
            ),
            ApiDependencies(workflow_starter=starter, repo_access=lambda i, r: access),
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                base_url="http://test",
                transport=httpx.ASGITransport(app=app),
                headers={"Authorization": "Bearer test-token"},
            ) as api,
        ):
            r = await api.put(
                "/api/v1/settings/github",
                json={"github_webhook_secret": "test-secret"},
            )
            assert r.status_code == 200
            yield Platform(app, api, gh, access, starter)


def _approving_review_response(messages):
    """Structured 'all criteria met' answer for the independent completion review."""
    import re

    from litellm import ModelResponse

    text = "\n".join(str(m.get("content") or "") for m in messages)
    ids = list(dict.fromkeys(re.findall(r"^- \[(C-[\w-]+)\] \(required\)", text, re.M)))
    body = {
        "verdicts": [{"id": i, "met": True, "reason": "test reviewer"} for i in ids],
        "incomplete_or_placeholder": False,
        "problems": [],
    }
    return ModelResponse(
        model="openai/gpt-4.1",
        choices=[{"message": {"role": "assistant", "content": json.dumps(body)}}],
        usage={"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
    )


def _is_review_call(kwargs) -> bool:
    messages = kwargs.get("messages") or []
    return bool(messages) and "INDEPENDENT COMPLETION REVIEW" in str(
        messages[0].get("content") or ""
    )


from unittest.mock import AsyncMock as _AsyncMock  # noqa: E402

_orig_asyncmock_init = _AsyncMock.__init__


def _wrap_review(mock):
    original = mock.side_effect
    iterator = iter(original) if isinstance(original, (list, tuple)) else original

    async def side_effect(*args, **kwargs):
        if _is_review_call(kwargs) or any("INDEPENDENT COMPLETION REVIEW" in str(a) for a in args):
            messages = kwargs.get("messages") or next(a for a in args if isinstance(a, list))
            return _approving_review_response(messages)
        if callable(iterator):
            result = iterator(*args, **kwargs)
            if hasattr(result, "__await__"):
                return await result
            return result
        if hasattr(iterator, "__next__"):
            item = next(iterator)
            if isinstance(item, BaseException):
                raise item
            return item
        return mock.return_value

    mock.side_effect = side_effect


def _asyncmock_init(self, *args, **kwargs):
    _orig_asyncmock_init(self, *args, **kwargs)
    if isinstance(kwargs.get("side_effect"), (list, tuple)):
        _wrap_review(self)


_AsyncMock.__init__ = _asyncmock_init
