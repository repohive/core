"""Tests for the redesigned evidence-gated code-changing agent loop and round-2 API fixes."""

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
from repohive_agents import (
    AgentLoopOrchestrator,
    CompletionGateError,
    build_task_contract,
)
from repohive_contracts import RepoEnvironment, RepoPolicy
from repohive_db import AgentRun, WebhookDelivery
from repohive_llm import LLMRouter, check_model_capabilities, validate_model_id
from repohive_policy import BaseConfiguration
from repohive_sandbox import LocalTestSandboxDriver, ZeroCredentialGuard
from sqlalchemy import select


@pytest.fixture
def repo_checkout(tmp_path: Path) -> tuple[str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    git("init", "-q")
    (repo / ".gitignore").write_text("__pycache__/\n*.pyc\n")
    (repo / "app.py").write_text("VALUE = 0\n\ndef compute():\n    return VALUE\n")
    (repo / "test_app.py").write_text(
        "import app\nassert app.compute() == 42, f'expected 42, got {app.compute()}'\n"
    )
    git("add", ".")
    git("-c", "user.name=Tester", "-c", "user.email=test@example.com", "commit", "-qm", "Initial")
    return str(repo), git("rev-parse", "HEAD")


@pytest.fixture
def local_runner():
    if not shutil.which("bwrap"):
        pytest.skip("Linux local sandbox requires bubblewrap")
    return LocalTestSandboxDriver(ZeroCredentialGuard(public_env={"CI": "true"}))


def _resp(text: str = "", tool: tuple[str, dict] | None = None) -> ModelResponse:
    msg: dict = {"role": "assistant", "content": text}
    if tool is not None:
        msg["tool_calls"] = [
            {
                "id": f"call-{tool[0]}",
                "type": "function",
                "function": {"name": tool[0], "arguments": json.dumps(tool[1])},
            }
        ]
    return ModelResponse(
        model="openai/gpt-4.1",
        choices=[{"message": msg}],
        usage={"prompt_tokens": 50, "completion_tokens": 15, "total_tokens": 65},
    )


def _policy(verify_cmds: list[str] | None = None) -> RepoPolicy:
    return RepoPolicy.model_validate(
        {
            "agents": {"fix": {"enabled": True, "allow": ["*.py"]}},
            "verify": {
                "commands": verify_cmds if verify_cmds is not None else ["python3 -B test_app.py"]
            },
        }
    )


async def test_declares_done_in_prose_without_edits_fails_honestly(local_runner, repo_checkout):
    source, sha = repo_checkout
    complete = AsyncMock(
        side_effect=[
            _resp(tool=("read_file", {"path": "app.py"})),
            _resp("I have fixed VALUE to 42 and all tests pass."),
            _resp("Everything is complete."),
            _resp("Done!"),
            _resp("Really done!"),
        ]
    )
    router = LLMRouter(
        ["openai/gpt-4.1"],
        completion=complete,
        prices_per_million={"openai/gpt-4.1": (Decimal(2), Decimal(8))},
    )
    orch = AgentLoopOrchestrator(router, local_runner, max_no_tool_turns=3)
    with pytest.raises(CompletionGateError, match="stopped calling tools"):
        await orch.run(
            agent="fix",
            tenant_id=uuid4(),
            config=BaseConfiguration(sha, _policy(), RepoEnvironment(), {}),
            source=source,
            request="Fix compute() so it returns 42.",
        )


async def test_finish_with_empty_diff_rejected_then_fails_honestly(local_runner, repo_checkout):
    source, sha = repo_checkout
    finish_call = _resp(
        tool=(
            "finish",
            {"summary": "Claimed fixed", "confidence": 0.99, "criteria_evidence": {}},
        )
    )
    complete = AsyncMock(side_effect=[finish_call, finish_call, finish_call])
    router = LLMRouter(
        ["openai/gpt-4.1"],
        completion=complete,
        prices_per_million={"openai/gpt-4.1": (Decimal(2), Decimal(8))},
    )
    orch = AgentLoopOrchestrator(router, local_runner, max_finish_rejections=3)
    with pytest.raises(CompletionGateError, match="empty patch"):
        await orch.run(
            agent="fix",
            tenant_id=uuid4(),
            config=BaseConfiguration(sha, _policy(), RepoEnvironment(), {}),
            source=source,
            request="Fix compute() so it returns 42.",
        )


async def test_comment_only_diff_rejected_then_repaired(local_runner, repo_checkout):
    source, sha = repo_checkout
    complete = AsyncMock(
        side_effect=[
            _resp(
                tool=(
                    "replace_in_file",
                    {
                        "path": "app.py",
                        "old_string": "VALUE = 0",
                        "new_string": "# TODO: set to 42\nVALUE = 0",
                    },
                )
            ),
            _resp(
                tool=(
                    "finish",
                    {"summary": "Added note", "confidence": 0.8, "criteria_evidence": {}},
                )
            ),
            _resp(
                tool=(
                    "replace_in_file",
                    {
                        "path": "app.py",
                        "old_string": "# TODO: set to 42\nVALUE = 0",
                        "new_string": "VALUE = 42",
                    },
                )
            ),
            _resp(
                tool=(
                    "finish",
                    {"summary": "Set VALUE to 42", "confidence": 0.95, "criteria_evidence": {}},
                )
            ),
        ]
    )
    router = LLMRouter(
        ["openai/gpt-4.1"],
        completion=complete,
        prices_per_million={"openai/gpt-4.1": (Decimal(2), Decimal(8))},
    )
    result = await AgentLoopOrchestrator(router, local_runner).run(
        agent="fix",
        tenant_id=uuid4(),
        config=BaseConfiguration(sha, _policy(), RepoEnvironment(), {}),
        source=source,
        request="Fix compute()",
    )
    assert result.verification == "passed"
    assert result.report.files_changed == ["app.py"]
    assert "VALUE = 42" in (result.changes["app.py"] or "")
    assert [a.kind for a in result.write_plan] == ["commit_files", "open_pr"]


async def test_verify_failure_triggers_repair_loop_and_succeeds(local_runner, repo_checkout):
    source, sha = repo_checkout
    complete = AsyncMock(
        side_effect=[
            _resp(
                tool=(
                    "replace_in_file",
                    {"path": "app.py", "old_string": "VALUE = 0", "new_string": "VALUE = 99"},
                )
            ),
            _resp(
                tool=(
                    "finish",
                    {"summary": "Set VALUE to 99", "confidence": 0.9, "criteria_evidence": {}},
                )
            ),
            _resp(
                tool=(
                    "replace_in_file",
                    {"path": "app.py", "old_string": "VALUE = 99", "new_string": "VALUE = 42"},
                )
            ),
            _resp(tool=("run_command", {"command": "python3 -B test_app.py"})),
            _resp(
                tool=(
                    "finish",
                    {
                        "summary": "Fixed compute() to return 42",
                        "confidence": 0.98,
                        "criteria_evidence": {},
                    },
                )
            ),
        ]
    )
    router = LLMRouter(
        ["openai/gpt-4.1"],
        completion=complete,
        prices_per_million={"openai/gpt-4.1": (Decimal(2), Decimal(8))},
    )
    result = await AgentLoopOrchestrator(router, local_runner).run(
        agent="fix",
        tenant_id=uuid4(),
        config=BaseConfiguration(sha, _policy(), RepoEnvironment(), {}),
        source=source,
        request="Fix compute()",
    )
    assert result.verification == "passed"
    assert [a.kind for a in result.write_plan] == ["commit_files", "open_pr"]


async def test_missing_criteria_evidence_rejected_then_accepted(local_runner, repo_checkout):
    source, sha = repo_checkout
    request = "Fix compute() bug:\n- compute() must return 42\n- keep test_app.py passing"
    contract = build_task_contract(
        "fix", request, BaseConfiguration(sha, _policy(), RepoEnvironment(), {})
    )
    issue_ids = [c.id for c in contract.acceptance_criteria if c.source == "issue"]
    assert len(issue_ids) >= 2

    complete = AsyncMock(
        side_effect=[
            _resp(tool=("search_files", {"pattern": "VALUE"})),
            _resp(
                tool=(
                    "replace_in_file",
                    {"path": "app.py", "old_string": "VALUE = 0", "new_string": "VALUE = 42"},
                )
            ),
            _resp(
                tool=("finish", {"summary": "Fixed", "confidence": 0.9, "criteria_evidence": {}})
            ),
            _resp(
                tool=(
                    "finish",
                    {
                        "summary": "Fixed compute() to return 42",
                        "confidence": 0.99,
                        "criteria_evidence": {
                            cid: "python3 -B test_app.py exited 0" for cid in issue_ids
                        },
                    },
                )
            ),
        ]
    )
    router = LLMRouter(
        ["openai/gpt-4.1"],
        completion=complete,
        prices_per_million={"openai/gpt-4.1": (Decimal(2), Decimal(8))},
    )
    result = await AgentLoopOrchestrator(router, local_runner).run(
        agent="fix",
        tenant_id=uuid4(),
        config=BaseConfiguration(sha, _policy(), RepoEnvironment(), {}),
        source=source,
        request=request,
    )
    assert result.verification == "passed"
    assert [a.kind for a in result.write_plan] == ["commit_files", "open_pr"]


def test_model_validation_and_capabilities():
    ok, _ = validate_model_id("openai/gpt-4.1")
    assert ok is True
    ok2, _ = validate_model_id("anthropic/claude-sonnet-4-5")
    assert ok2 is True
    ok3, _ = validate_model_id("openrouter/anthropic/claude-sonnet-4-5")
    assert ok3 is True

    bad1, err1 = validate_model_id("gpt-4.1")
    assert not bad1 and "provider prefix" in err1
    bad2, err2 = validate_model_id("openai/gpt-999-nonexistent")
    assert not bad2 and "Unrecognized openai model" in err2
    bad3, err3 = validate_model_id("unknownprov/foo")
    assert not bad3 and "Unsupported provider" in err3

    caps_small = check_model_capabilities("openai/gpt-4o-mini")
    assert caps_small.is_small_model is True and caps_small.warning
    caps_strong = check_model_capabilities("openai/gpt-4.1")
    assert caps_strong.is_small_model is False and caps_strong.supports_tools is True


async def test_llm_settings_partial_update_validation_and_live_test(platform):
    api = platform.client
    r1 = await api.put(
        "/api/v1/settings/llm",
        json={
            "default_model": "openai/gpt-4.1",
            "fallback_models": ["anthropic/claude-sonnet-4-5"],
            "openai_api_key": "sk-proj-secretkeyvalue12345",
        },
    )
    assert r1.status_code == 200, r1.text
    assert r1.json()["fallback_models"] == ["anthropic/claude-sonnet-4-5"]

    r2 = await api.put(
        "/api/v1/settings/llm",
        json={"default_model": "openai/gpt-4o"},
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["default_model"] == "openai/gpt-4o"
    assert r2.json()["fallback_models"] == ["anthropic/claude-sonnet-4-5"]

    r_bad = await api.put(
        "/api/v1/settings/llm",
        json={"default_model": "openai/totally-fake-model-xyz"},
    )
    assert r_bad.status_code == 422

    platform.app.state.llm_test_completion = AsyncMock(
        side_effect=RuntimeError("401 invalid_api_key sk-proj-secretkeyvalue12345")
    )
    t_fail = await api.post(
        "/api/v1/settings/llm/test", json={"provider": "openai", "model": "openai/gpt-4.1"}
    )
    assert t_fail.status_code == 200
    body_fail = t_fail.json()
    assert body_fail["ok"] is False
    assert "sk-proj-secretkeyvalue12345" not in body_fail["error"]
    assert "[REDACTED]" in body_fail["error"]

    platform.app.state.llm_test_completion = AsyncMock(return_value={"ok": True})
    t_ok = await api.post(
        "/api/v1/settings/llm/test", json={"provider": "openai", "model": "openai/gpt-4.1"}
    )
    assert t_ok.status_code == 200
    body_ok = t_ok.json()
    assert body_ok["ok"] is True
    assert body_ok["supports_tools"] is True
    assert body_ok["verified_at"] is not None


async def test_webhook_delivery_status_lifecycle(platform):
    from test_worker_workflow import setup_run

    ref, acts, _, _ = await setup_run(platform, agent="triage")
    db = platform.app.state.db
    async with db.tenant_session(ref.tenant_id) as s:
        delivery = WebhookDelivery(
            tenant_id=ref.tenant_id,
            delivery_id=f"deliv-{ref.run_id}",
            event="issue_comment",
            status="queued",
        )
        s.add(delivery)
        await s.flush()
        run = await s.get(AgentRun, ref.run_id)
        run.delivery_id = delivery.id
        delivery_pk = delivery.id

    await acts.fetch_base_policy(ref)
    await acts.provision_sandbox_and_clone(ref)
    await acts.run_agent_loop(ref)
    async with db.tenant_session(ref.tenant_id) as s:
        d_running = await s.scalar(select(WebhookDelivery).where(WebhookDelivery.id == delivery_pk))
        assert d_running is not None and d_running.status == "running"

    await acts.run_verify_commands(ref)
    await acts.cleanup_sandbox(ref)
    await acts.execute_write_gate(ref)
    await acts.record_usage(ref, "DONE")

    async with db.tenant_session(ref.tenant_id) as s:
        d_done = await s.scalar(select(WebhookDelivery).where(WebhookDelivery.id == delivery_pk))
        assert d_done is not None and d_done.status == "processed"


async def test_extra_tool_arguments_are_reported_not_fatal(local_runner, repo_checkout):
    source, sha = repo_checkout
    complete = AsyncMock(
        side_effect=[
            # Model sends an unexpected extra "path" with apply_patch (crashed run a2cc969e).
            _resp(
                tool=(
                    "apply_patch",
                    {
                        "path": "app.py",
                        "patch": "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-VALUE = 0\n+VALUE = 42\n",
                    },
                )
            ),
            # Unknown tool name must not abort the run either.
            _resp(tool=("edit_file", {"path": "app.py"})),
            # Missing required argument -> error returned to the model.
            _resp(tool=("replace_in_file", {"path": "app.py", "old_string": "VALUE = 0"})),
            # Alias "file_path" is accepted.
            _resp(
                tool=(
                    "replace_in_file",
                    {"file_path": "app.py", "old_string": "VALUE = 0", "new_string": "VALUE = 42"},
                )
            ),
            _resp(
                tool=(
                    "finish",
                    {"summary": "Set VALUE to 42", "confidence": 0.95, "criteria_evidence": {}},
                )
            ),
        ]
    )
    router = LLMRouter(
        ["openai/gpt-4.1"],
        completion=complete,
        prices_per_million={"openai/gpt-4.1": (Decimal(2), Decimal(8))},
    )
    result = await AgentLoopOrchestrator(router, local_runner).run(
        agent="fix",
        tenant_id=uuid4(),
        config=BaseConfiguration(sha, _policy(), RepoEnvironment(), {}),
        source=source,
        request="Fix compute()",
    )
    assert result.verification == "passed"
    assert "VALUE = 42" in (result.changes["app.py"] or "")
    assert [a.kind for a in result.write_plan] == ["commit_files", "open_pr"]


def _big_resp(tool: tuple[str, dict], prompt_tokens: int = 3000) -> ModelResponse:
    resp = _resp(tool=tool)
    resp.usage = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": 15,
        "total_tokens": prompt_tokens + 15,
    }
    return resp


async def test_token_budget_exhausted_after_verified_edit_is_gated_not_discarded(
    local_runner, repo_checkout
):
    source, sha = repo_checkout
    complete = AsyncMock(
        side_effect=[
            _big_resp(
                (
                    "replace_in_file",
                    {"path": "app.py", "old_string": "VALUE = 0", "new_string": "VALUE = 42"},
                )
            ),
            _big_resp(("run_command", {"command": "python3 -B test_app.py"})),
            _big_resp(("diff", {})),
            _big_resp(("diff", {})),
            _big_resp(("diff", {})),
            _big_resp(("diff", {})),
        ]
    )
    router = LLMRouter(
        ["openai/gpt-4.1"],
        completion=complete,
        prices_per_million={"openai/gpt-4.1": (Decimal(2), Decimal(8))},
    )
    result = await AgentLoopOrchestrator(router, local_runner, token_budget=9000).run(
        agent="fix",
        tenant_id=uuid4(),
        config=BaseConfiguration(sha, _policy(), RepoEnvironment(), {}),
        source=source,
        request="Fix compute()",
    )
    assert result.verification == "passed"
    assert "VALUE = 42" in (result.changes["app.py"] or "")
    assert [a.kind for a in result.write_plan] == ["commit_files", "open_pr"]
    assert "Completion Gate verified the changed tree" in result.report.summary


async def test_token_budget_exhausted_with_broken_edit_still_fails(local_runner, repo_checkout):
    source, sha = repo_checkout
    complete = AsyncMock(
        side_effect=[
            _big_resp(
                (
                    "replace_in_file",
                    {"path": "app.py", "old_string": "VALUE = 0", "new_string": "VALUE = 7"},
                )
            ),
            _big_resp(("diff", {})),
            _big_resp(("diff", {})),
            _big_resp(("diff", {})),
            _big_resp(("diff", {})),
        ]
    )
    router = LLMRouter(
        ["openai/gpt-4.1"],
        completion=complete,
        prices_per_million={"openai/gpt-4.1": (Decimal(2), Decimal(8))},
    )
    with pytest.raises(
        Exception, match="Insufficient tokens|Provider usage exceeded|Completion Gate|verify"
    ):
        await AgentLoopOrchestrator(router, local_runner, token_budget=9000).run(
            agent="fix",
            tenant_id=uuid4(),
            config=BaseConfiguration(sha, _policy(), RepoEnvironment(), {}),
            source=source,
            request="Fix compute()",
        )


async def test_diff_tool_bounds_huge_generated_lines(local_runner, repo_checkout):
    source, sha = repo_checkout
    complete = AsyncMock(
        side_effect=[
            _resp(
                tool=(
                    "write_file",
                    {"path": "bundle.py", "content": "X = '" + "a" * 200000 + "'\n"},
                )
            ),
            _resp(tool=("diff", {})),
            _resp(
                tool=(
                    "replace_in_file",
                    {"path": "app.py", "old_string": "VALUE = 0", "new_string": "VALUE = 42"},
                )
            ),
            _resp(
                tool=("finish", {"summary": "Fixed", "confidence": 0.9, "criteria_evidence": {}})
            ),
        ]
    )
    router = LLMRouter(
        ["openai/gpt-4.1"],
        completion=complete,
        prices_per_million={"openai/gpt-4.1": (Decimal(2), Decimal(8))},
    )
    policy = RepoPolicy.model_validate(
        {
            "agents": {"fix": {"enabled": True, "allow": ["*.py"]}},
            "verify": {"commands": ["python3 -B test_app.py"]},
        }
    )
    await AgentLoopOrchestrator(router, local_runner).run(
        agent="fix",
        tenant_id=uuid4(),
        config=BaseConfiguration(sha, policy, RepoEnvironment(), {}),
        source=source,
        request="Fix compute()",
    )
    seen = [
        str(m.get("content") or "")
        for call in complete.call_args_list
        for m in (call.kwargs.get("messages") or (call.args[0] if call.args else []))
        if isinstance(m, dict) and m.get("role") == "tool"
    ]
    diff_msgs = [s for s in seen if "Diff stat:" in s]
    assert diff_msgs, "diff output was not returned to the model"
    assert all(len(s) < 12000 for s in diff_msgs)
    assert any("more chars on this line" in s for s in diff_msgs)
