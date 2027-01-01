from repohive_github.writer import GITHUB_TITLE_LIMIT, pr_title


def test_pr_title_is_bounded_to_github_limit():
    summary = (
        "Refactored the build to emit a tiny bookmarklet loader (<2000 chars), output both a "
        "loader ('dist/bookmarklet.txt') and a full bundle ('dist/tile-tangle-bot.bundle.js'), "
        "and updated README and tests accordingly. Loader now injects via CDN, avoids double "
        "injection, and all acceptance/test criteria are met."
    )
    assert len(summary) == 306
    title = pr_title(summary)
    assert len(title) <= GITHUB_TITLE_LIMIT
    assert title.endswith("…")
    assert summary.startswith(title[:-1])


def test_pr_title_keeps_short_titles_and_uses_first_line():
    assert pr_title("Fix bookmarklet size") == "Fix bookmarklet size"
    assert pr_title("\n\nFirst line\nSecond line") == "First line"
    assert pr_title("   ") == "RepoHive changes"


def test_open_pr_token_can_read_contents():
    import json
    from unittest.mock import AsyncMock
    from uuid import uuid4

    import httpx
    from repohive_contracts import FixReport, RepoEnvironment, RepoPolicy
    from repohive_github.reader import GitHubBaseReader, RepoAccess
    from repohive_github.writer import GitHubWriteGate
    from repohive_policy import BaseConfiguration

    base, head = "a" * 40, "b" * 40
    branch = ""
    issued: list[dict] = []

    def github(req):
        nonlocal branch
        path = req.url.path.removeprefix("/repos/acme/repo")
        if req.method == "POST":
            payload = json.loads(req.content)
            if path == "/git/trees":
                return httpx.Response(201, json={"sha": "newtree"})
            if path == "/git/commits":
                return httpx.Response(201, json={"sha": head})
            if path == "/git/refs":
                branch = payload["ref"].removeprefix("refs/heads/")
                return httpx.Response(201, json={"object": {"sha": head}})
            if path == "/pulls":
                return httpx.Response(201, json={"number": 1})
        elif path == f"/git/commits/{base}":
            return httpx.Response(200, json={"tree": {"sha": "basetree"}})
        elif path == "/git/trees/basetree":
            return httpx.Response(200, json={"tree": [], "truncated": False})
        elif path == "/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": base}})
        elif path == "/git/ref/heads/" + branch:
            return httpx.Response(200, json={"object": {"sha": head}})
        raise AssertionError(path)

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(github), base_url="https://api.github.com"
        ) as client:
            tokens = AsyncMock()
            tokens.get.return_value.value = "test"

            async def record(installation, repository, permissions):
                issued.append(dict(permissions))
                return tokens.get.return_value

            tokens.get.side_effect = record
            reader = GitHubBaseReader(RepoAccess(client, tokens, 1, 9, "acme/repo"), base)
            gate = GitHubWriteGate(
                reader,
                BaseConfiguration(
                    base,
                    RepoPolicy.model_validate(
                        {"agents": {"fix": {"enabled": True, "allow": ["**"]}}}
                    ),
                    RepoEnvironment(),
                    {},
                ),
                "fix",
                FixReport(
                    summary="Fix", confidence=1, files_changed=[], patch="", verification="passed"
                ),
                uuid4(),
                AsyncMock(return_value=True),
            )
            await gate.commit_files({"src/app": "ok\n"})
            issued.clear()
            assert (await gate.open_pr("main", "Fix", "Body"))["number"] == 1

    import asyncio

    asyncio.run(run())
    pull_tokens = [p for p in issued if p.get("pull_requests") == "write"]
    assert pull_tokens, issued
    assert all(p.get("contents") == "read" for p in pull_tokens), pull_tokens


def test_write_errors_include_github_response_message():
    import asyncio
    from unittest.mock import AsyncMock
    from uuid import uuid4

    import httpx
    import pytest
    from repohive_contracts import FixReport, RepoEnvironment, RepoPolicy
    from repohive_github.reader import GitHubBaseReader, RepoAccess
    from repohive_github.writer import GitHubWriteGate
    from repohive_policy import BaseConfiguration

    def github(req):
        return httpx.Response(
            422,
            json={
                "message": "Validation Failed",
                "errors": [
                    {
                        "resource": "PullRequest",
                        "code": "custom",
                        "message": "not all refs are readable",
                    }
                ],
            },
        )

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(github), base_url="https://api.github.com"
        ) as client:
            tokens = AsyncMock()
            tokens.get.return_value.value = "test"
            reader = GitHubBaseReader(RepoAccess(client, tokens, 1, 9, "acme/repo"), "a" * 40)
            gate = GitHubWriteGate(
                reader,
                BaseConfiguration(
                    "a" * 40,
                    RepoPolicy.model_validate(
                        {"agents": {"fix": {"enabled": True, "allow": ["**"]}}}
                    ),
                    RepoEnvironment(),
                    {},
                ),
                "fix",
                FixReport(
                    summary="Fix", confidence=1, files_changed=[], patch="", verification="passed"
                ),
                uuid4(),
                AsyncMock(return_value=True),
            )
            with pytest.raises(httpx.HTTPStatusError) as info:
                await gate._write("POST", "/pulls", "pull_requests", {})
            assert info.value.response.status_code == 422
            assert "Validation Failed" in str(info.value)
            assert "not all refs are readable" in str(info.value)

    asyncio.run(run())
