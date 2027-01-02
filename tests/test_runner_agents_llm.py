from __future__ import annotations

import json
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from litellm import ModelResponse
from pydantic import SecretStr
from repohive_agents import AGENTS, AgentLoopOrchestrator
from repohive_agents.orchestrator import default_skill
from repohive_contracts import RepoEnvironment, RepoPolicy, TriageReport
from repohive_llm import LLMRouter, TokenBudgetExceeded, Usage
from repohive_policy import BaseConfiguration
from repohive_sandbox import LocalTestSandboxDriver, ZeroCredentialGuard


@pytest.fixture
def checkout(tmp_path: Path) -> tuple[str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    git("init", "-q")
    (repo / "app.py").write_text("x = 0\n")
    git("add", ".")
    git("-c", "user.name=Tester", "-c", "user.email=test@example.com", "commit", "-qm", "Initial")
    return str(repo), git("rev-parse", "HEAD")


@pytest.fixture
def runner():
    if not shutil.which("bwrap"):
        pytest.skip("Linux local sandbox requires bubblewrap")
    return LocalTestSandboxDriver(
        ZeroCredentialGuard(public_env={"CI": "true", "GITHUB_TOKEN": "secret"})
    )


def response(text="", tool=None):
    message = {"role": "assistant", "content": text}
    if tool:
        message["tool_calls"] = [
            {
                "id": "call-1",
                "type": "function",
                "function": {"name": tool[0], "arguments": json.dumps(tool[1])},
            }
        ]
    return ModelResponse(
        model="gpt-4o-mini",
        choices=[{"message": message}],
        usage={"prompt_tokens": 40, "completion_tokens": 10, "total_tokens": 50},
    )


async def test_real_checkout_and_cleanup(runner, checkout, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "private")
    env = RepoEnvironment(env_allowlist=["GITHUB_TOKEN", "OPENAI_API_KEY", "CI"], timeout_seconds=8)
    await runner.start(env)
    try:
        with pytest.raises(RuntimeError):
            await runner.exec("true")
        await runner.clone_repo(*checkout)
        assert await runner.read_file("app.py") == "x = 0\n"
        proc = await runner.exec("env && git remote -v && git config --list --local")
        assert "CI=true" in proc.stdout.decode()
        assert all(
            value not in proc.stdout.decode()
            for value in ("GITHUB_TOKEN", "OPENAI_API_KEY", "credential", "remote.origin")
        )
        await runner.write_file("new/file.txt", "new\n")
        assert "+new" in await runner.diff()
        with pytest.raises(ValueError):
            await runner.read_file("../outside")
        with pytest.raises(TimeoutError):
            await runner.exec("sleep 5", timeout=0.05)
    finally:
        await runner.stop()
    assert runner.directory is None
    with pytest.raises(PermissionError):
        await runner.start(RepoEnvironment(network_allowlist=["public.example"]))


async def test_tool_loop_verifies_real_tree_and_proposes_pr(runner, checkout):
    complete = AsyncMock(
        side_effect=[
            response(tool=("write_file", {"path": "app.py", "content": "x = 1\n"})),
            response(
                tool=(
                    "finish",
                    {
                        "summary": "correct x",
                        "confidence": 0.9,
                        "criteria_evidence": {},
                    },
                )
            ),
        ]
    )
    router = LLMRouter(
        ["gpt-4o-mini"],
        completion=complete,
        prices_per_million={"gpt-4o-mini": (Decimal(1), Decimal(2))},
    )
    agent = AgentLoopOrchestrator(router, runner)
    source, sha = checkout
    rules = RepoPolicy.model_validate(
        {
            "agents": {"fix": {"enabled": True, "allow": ["*.py"]}},
            "verify": {"commands": ["python3 -c 'import app; assert app.x == 1'"]},
        }
    )
    result = await agent.run(
        agent="fix",
        tenant_id=uuid4(),
        config=BaseConfiguration(sha, rules, RepoEnvironment(), {}),
        source=source,
        request="Correct x",
    )
    assert result.verification == result.report.verification == "passed"
    assert result.changes["app.py"] == "x = 1\n"
    assert result.report.files_changed == ["app.py"]
    assert [a.kind for a in result.write_plan] == ["commit_files", "open_pr"]
    assert result.prompt_tokens == 90 and runner.directory is None


async def test_router_retry_fallback_byok_and_budget():
    tenant = uuid4()
    report = TriageReport(
        summary="s",
        confidence=1,
        classification="question",
        repro_steps=[],
        root_cause=None,
        labels=[],
    )
    completion = AsyncMock(
        side_effect=[
            RuntimeError("unavailable"),
            response("bad json"),
            response(report.model_dump_json()),
        ]
    )
    resolve = AsyncMock(return_value=SecretStr("only-this-tenant"))
    models = ["gpt-4o-mini", "gpt-4o"]
    router = LLMRouter(
        models,
        key_resolver=resolve,
        completion=completion,
        prices_per_million={m: (Decimal(1), Decimal(2)) for m in models},
    )
    usage = Usage()
    result = await router.complete(
        tenant, [{"role": "user", "content": "classify"}], TriageReport, byok=True, usage=usage
    )
    assert result.parsed == report and result.model == models[1]
    assert (result.prompt_tokens, result.completion_tokens, result.cost_usd) == (
        80,
        20,
        Decimal("0.00012"),
    )
    assert all(c.kwargs["api_key"] == "only-this-tenant" for c in completion.await_args_list)
    assert resolve.await_args.args == (tenant, "openai")
    with pytest.raises(TokenBudgetExceeded):
        await router.complete(tenant, [], TriageReport, token_budget=1)
    assert completion.await_count == 3


@pytest.mark.parametrize("name", AGENTS)
def test_agent_skill_and_schema(name):
    assert default_skill(name).strip()
    assert AGENTS[name].report.model_json_schema()["additionalProperties"] is False


@pytest.fixture
def agent_checkout(name: str, checkout: tuple[str, str]) -> tuple[str, str, str | None]:
    source, sha = checkout
    if name not in {"rebase", "review"}:
        return source, sha, None

    def git(*args: str) -> str:
        return subprocess.check_output(
            [
                "git",
                "-C",
                source,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=test@example.org",
                *args,
            ],
            text=True,
        ).strip()

    git("checkout", "-qb", "feature")
    (Path(source) / "app.py").write_text("x = 2\n")
    git("commit", "-qam", "Proposed change")
    head = git("rev-parse", "HEAD")
    git("checkout", "-q", "--detach", sha)
    (Path(source) / "news").write_text("upstream change\n")
    git("add", "news")
    git("commit", "-qm", "Upstream change")
    return source, git("rev-parse", "HEAD"), head


@pytest.mark.parametrize(
    ("name", "fields", "actions"),
    [
        (
            "triage",
            {
                "classification": "bug",
                "repro_steps": ["run app"],
                "root_cause": "incorrect default",
                "labels": ["bug"],
                "next_agent": "fix",
            },
            ["comment", "add_labels", "handoff"],
        ),
        ("review", {"verdict": "approve", "findings": []}, ["review"]),
        (
            "plan",
            {"tasks": [{"key": "t1", "title": "Change x", "file_scope": ["app.py"]}]},
            ["save_plan"],
        ),
        (
            "bump_deps",
            {
                "upgrades": [{"package": "sample", "previous": "1", "pinned_version": "2"}],
                "breakages_fixed": [],
                "changelog_notes": [],
                "verification": "skipped",
            },
            ["commit_files", "open_pr"],
        ),
        (
            "build",
            {"task_key": "t1", "patch": "", "files_changed": [], "verification": "skipped"},
            ["commit_files", "open_pr"],
        ),
        (
            "rebase",
            {"conflict_resolutions": [], "verification": "skipped"},
            ["commit_files", "update_rebased_pr", "handoff"],
        ),
    ],
)
async def test_agent_plans_against_real_git_tree(name, fields, actions, agent_checkout, runner):
    from repohive_agents import ApprovedTask

    source, sha, head = agent_checkout
    report = AGENTS[name].report.model_validate(dict(summary="Summary", confidence=1, **fields))
    if name in {"build", "bump_deps", "rebase"}:
        finish_payload = {"summary": "Summary", "confidence": 1, "criteria_evidence": {}}
        if name == "build":
            finish_payload["task_key"] = "t1"
        elif name == "bump_deps":
            finish_payload["upgrades"] = fields["upgrades"]
        elif name == "rebase":
            finish_payload["conflict_resolutions"] = fields["conflict_resolutions"]
        responses = [response(tool=("finish", finish_payload))]
        if name in {"build", "bump_deps"}:
            responses.insert(0, response(tool=("write_file", {"path": "app.py", "content": "x = 2\n"})))
    else:
        responses = [response(report.model_dump_json())]
    policy = RepoPolicy.model_validate(
        {"agents": {name: {"enabled": True, "allow": ["app.py"]}}, "verify": {"commands": ["true"]}}
    )
    router = LLMRouter(
        ["gpt-4o-mini"],
        completion=AsyncMock(side_effect=responses),
        prices_per_million={"gpt-4o-mini": (Decimal(1), Decimal(1))},
    )
    result = await AgentLoopOrchestrator(router, runner).run(
        agent=name,
        tenant_id=uuid4(),
        config=BaseConfiguration(sha, policy, RepoEnvironment(), {}),
        source=source,
        head_sha=head,
        task=ApprovedTask("t1", ("app.py",)) if name == "build" else None,
        request="Handle this request",
    )
    from repohive_agents.definition import writes_code

    assert result.verification == ("passed" if writes_code(AGENTS[name]) else "skipped")
    assert [a.kind for a in result.write_plan] == actions
    if name == "review":
        assert "upstream change" not in result.patch
    if name == "rebase":
        assert result.changes == {"app.py": "x = 2\n"}
