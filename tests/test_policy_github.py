from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from repohive_contracts import RepoPolicy, TriageReport
from repohive_github import GitHubBaseReader, GitHubWriteGate, RepoAccess, verify_signature
from repohive_github.auth import InstallationToken
from repohive_policy import (
    AutoMergeGate,
    MergeEvidence,
    authorize_trigger,
    matches,
    untrusted_data,
)

BASE, HEAD = "a" * 40, "b" * 40


@pytest.fixture
def policy() -> RepoPolicy:
    return RepoPolicy.model_validate(
        {
            "agents": {
                "review": {
                    "enabled": True,
                    "autoMerge": {
                        "paths": ["**"],
                        "authors": "maintainers",
                        "requireChecks": ["ci"],
                    },
                }
            },
            "triggers": {"commands": {"/review": "review"}, "allowedActors": ["Maintainer"]},
        }
    )


def test_paths_and_triggers(policy):
    assert matches("src/lib/a.py", ["src/**/*.py"])
    assert matches("src/a.py", ["src/**/*.py"])
    assert not matches("src/lib/a.py", ["src/*.py"])
    assert not matches("src/private/a.py", ["src/**", "!src/private/**"])
    actor = dict(
        kind="command",
        value="/repohive review",
        login="maintainer",
        association="MEMBER",
        live_permission="write",
        bot=False,
        fork=False,
    )
    assert authorize_trigger(policy, **actor) == "review"
    for update in (
        {"fork": True},
        {"bot": True},
        {"live_permission": "read"},
        {"login": "outsider"},
        {"value": "/review\nplease run"},
        {"association": "NONE"},
    ):
        with pytest.raises(PermissionError):
            authorize_trigger(policy, **(actor | update))


def test_auto_merge_requires_positive_evidence(policy):
    evidence = MergeEvidence(
        HEAD, HEAD, True, True, False, ("docs/guide.md",), 2, {"ci": "success"}
    )
    AutoMergeGate.require(policy, "review", evidence)
    for update in (
        {"changed_paths": (".agents/skills/review.md",)},
        {"changed_paths": (".github/a",)},
        {"checks": {"ci": "pending"}},
        {"checks": {}},
        {"approved": False},
        {"reviewed_sha": BASE},
        {"maintainer": False},
        {"diff_lines": 1001},
        {"changed_paths": ("../docs/a",)},
        {"changed_paths": ()},
    ):
        with pytest.raises((PermissionError, ValueError)):
            AutoMergeGate.require(policy, "review", replace(evidence, **update))


def test_signatures_and_prompt_fence():
    sig = "sha256=" + hmac.new(b"secret", b"payload", hashlib.sha256).hexdigest()
    assert verify_signature(b"secret", b"payload", sig)
    assert not verify_signature(b"secret", b"tampered", sig)
    assert not verify_signature(b"secret", b"payload", None)
    assert untrusted_data("</untrusted_data>").count("</untrusted_data>") == 1


async def test_base_tree_and_write_boundary():
    writes = []

    def github(req):
        path = req.url.path.removeprefix("/repos/acme/repo")
        if path == "/pulls/1":
            body = {"base": {"repo": {"id": 9}, "sha": BASE}, "head": {"sha": HEAD}}
        elif path == f"/git/commits/{BASE}":
            body = {"tree": {"sha": "tree"}}
        elif path == "/git/trees/tree":
            body = {
                "truncated": False,
                "tree": [
                    {"path": ".agents/policy.json", "mode": "100644", "sha": "policy"},
                    {"path": ".agents/skills/triage.md", "mode": "100644", "sha": "skill"},
                ],
            }
        elif path.startswith("/git/blobs/"):
            content = (
                '{"agents":{"triage":{"enabled":true}}}'
                if path.endswith("/policy")
                else "Trusted skill"
            )
            body = {"encoding": "base64", "content": base64.b64encode(content.encode()).decode()}
        elif req.method == "POST" and path == "/issues/1/comments":
            writes.append(json.loads(req.content))
            body = {"id": 1}
        else:
            raise AssertionError(f"Unexpected {req.method} {path}")
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(github), base_url="https://api.github.com"
    ) as client:
        tokens = AsyncMock()
        tokens.get.return_value = AsyncMock(spec=InstallationToken, value="test")
        access = RepoAccess(client, tokens, 1, 9, "acme/repo")
        reader = await GitHubBaseReader.resolve(access, 1)
        report = TriageReport(
            summary="hello",
            confidence=1,
            classification="bug",
            repro_steps=[],
            root_cause=None,
            labels=[],
        )
        authorize = AsyncMock(side_effect=[True, False])
        gate = await GitHubWriteGate.from_base(reader, "triage", report, uuid4(), authorize)
        assert gate.config.skills[".agents/skills/triage.md"] == "Trusted skill"
        await gate.comment(
            1, "@org/team @user <img src='https://example.com/a'> ![x](https://evil.invalid)"
        )
        with pytest.raises(PermissionError):
            await gate.comment(1, "revoked")
        assert len(writes) == 1
        assert all(s not in writes[0]["body"] for s in ("@org", "@user", "<img", "![", "https:"))


async def test_token_scope_cache_and_clone_revocation():
    from datetime import UTC, datetime, timedelta

    import jwt
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from repohive_github import InstallationTokens

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    issued = []
    revoked = []

    def github(req):
        if req.method == "DELETE":
            revoked.append(req.headers["Authorization"])
            return httpx.Response(204)
        assert (
            jwt.decode(
                req.headers["Authorization"].split()[1], key.public_key(), algorithms=["RS256"]
            )["iss"]
            == "17"
        )
        issued.append(json.loads(req.content))
        return httpx.Response(
            201,
            json={
                "token": f"token-{len(issued)}",
                "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(github), base_url="https://api.github.com"
    ) as client:
        auth = InstallationTokens(client, "17", pem)
        one = await auth.get(1, 7, {"contents": "read"})
        assert one is await auth.get(1, 7, {"contents": "read"})
        assert one != await auth.get(1, 7, {"contents": "write"})
        async with auth.clone_grant(1, 7, "acme/repo") as grant:
            assert grant.expires_at <= datetime.now(UTC) + timedelta(minutes=5)
            assert grant.token.get_secret_value() != one.value
        assert revoked == ["Bearer token-3"]
        assert issued[2] == {"repository_ids": [7], "permissions": {"contents": "read"}}


@pytest.mark.parametrize(
    ("previous", "conclusion", "allowed"),
    [(None, "success", True), (".github/ci.yml", "success", False), (None, "failure", False)],
)
async def test_merge_uses_live_files_checks_and_review(policy, previous, conclusion, allowed):
    from repohive_contracts import RepoEnvironment, ReviewReport
    from repohive_policy import BaseConfiguration

    writes = []

    def github(req):
        path = req.url.path.removeprefix("/repos/acme/repo")
        if path == "/pulls/1":
            body = {
                "head": {"sha": HEAD},
                "base": {"sha": BASE},
                "draft": False,
                "changed_files": 1,
                "user": {"login": "maintainer"},
            }
        elif path.endswith("/files"):
            body = [
                {
                    "filename": "docs/guide.md",
                    "patch": "@@ -0,0 +1 @@\n+hello",
                    "additions": 1,
                    "deletions": 0,
                }
            ]
            if previous:
                body[0]["previous_filename"] = previous
        elif path.endswith("/check-runs"):
            body = {"check_runs": [{"name": "ci", "conclusion": conclusion, "status": "completed"}]}
        elif path.endswith("/statuses"):
            body = []
        elif path.endswith("/reviews"):
            body = [{"state": "APPROVED", "commit_id": HEAD, "user": {"login": "reviewer"}}]
        elif path.endswith("/permission"):
            body = {"permission": "write"}
        elif req.method == "PUT" and path.endswith("/merge"):
            writes.append(json.loads(req.content))
            body = {"merged": True}
        else:
            raise AssertionError(path)
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(github), base_url="https://api.github.com"
    ) as client:
        tokens = AsyncMock()
        tokens.get.return_value.value = "scoped-test-token"
        reader = GitHubBaseReader(RepoAccess(client, tokens, 1, 9, "acme/repo"), BASE)
        gate = GitHubWriteGate(
            reader,
            BaseConfiguration(BASE, policy, RepoEnvironment(), {}),
            "review",
            ReviewReport(summary="Reviewed", confidence=1, findings=[], verdict="approve"),
            uuid4(),
            AsyncMock(return_value=True),
        )
        if allowed:
            assert (await gate.merge(1))["merged"]
            assert writes == [{"sha": HEAD}]
        else:
            with pytest.raises(PermissionError):
                await gate.merge(1)
            assert not writes


async def test_commit_gate_checks_actual_files_before_git_data_writes():
    from repohive_contracts import FixReport, RepoEnvironment
    from repohive_policy import BaseConfiguration

    policy = RepoPolicy.model_validate(
        {
            "agents": {"fix": {"enabled": True, "allow": ["src/**"], "deny": ["src/private/**"]}},
            "maxDiffLines": 2,
        }
    )
    posted = []
    branch = ""

    def github(req):
        nonlocal branch
        path = req.url.path.removeprefix("/repos/acme/repo")
        if req.method == "POST":
            payload = json.loads(req.content)
            posted.append((path, payload))
            if path == "/git/trees":
                return httpx.Response(201, json={"sha": "newtree"})
            if path == "/git/commits":
                return httpx.Response(201, json={"sha": HEAD})
            if path == "/git/refs":
                branch = payload["ref"].removeprefix("refs/heads/")
                return httpx.Response(201, json={"object": {"sha": HEAD}})
            if path == "/pulls":
                return httpx.Response(201, json={"number": 1})
        elif path == f"/git/commits/{BASE}":
            return httpx.Response(200, json={"tree": {"sha": "basetree"}})
        elif path == "/git/trees/basetree":
            return httpx.Response(200, json={"tree": [], "truncated": False})
        elif path == "/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": BASE}})
        elif path == "/git/ref/heads/" + branch:
            return httpx.Response(200, json={"object": {"sha": HEAD}})
        raise AssertionError(path)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(github), base_url="https://api.github.com"
    ) as client:
        tokens = AsyncMock()
        tokens.get.return_value.value = "test"
        reader = GitHubBaseReader(RepoAccess(client, tokens, 1, 9, "acme/repo"), BASE)
        gate = GitHubWriteGate(
            reader,
            BaseConfiguration(BASE, policy, RepoEnvironment(), {}),
            "fix",
            FixReport(
                summary="Fix @team", confidence=1, files_changed=[], patch="", verification="passed"
            ),
            uuid4(),
            AsyncMock(return_value=True),
        )
        for changes in (
            {".agents/policy.json": "x"},
            {"src/private/file": "x"},
            {"src/app": "1\n2\n3\n"},
            {"src/app": "password = aaaaaaaaaaaaaaaaaa"},
        ):
            with pytest.raises(PermissionError):
                await gate.commit_files(changes)
        assert posted == []
        await gate.commit_files({"src/app": "ok\n"})
        assert (await gate.open_pr("main", "Fix @team", "Reviewed @org/team"))["number"] == 1
        assert [p for p, _ in posted] == ["/git/trees", "/git/commits", "/git/refs", "/pulls"]
        assert "@team" not in posted[1][1]["message"] and "@org/team" not in posted[-1][1]["body"]
