import asyncio
import json
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from conftest import BASE, HEAD
from litellm import ModelResponse
from pydantic import SecretStr
from repohive_agents import CompletionGateError
from repohive_contracts import FixReport, Plan, ReviewReport, TriageReport
from repohive_db import Repository, Tenant
from repohive_llm import LLMRouter, ProviderKeyVault
from repohive_sandbox.process import Result
from repohive_worker.activities import AgentActivities
from repohive_worker.workflows import AgentRunWorkflow
from sqlalchemy import select
from temporalio import workflow
from temporalio.converter import DataConverter
from temporalio.exceptions import ApplicationError
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner


class Runner:
    """Deterministic sandbox boundary. The orchestrator and verifier run their normal code."""

    def __init__(self, gh):
        self.gh = gh
        self.commands = []
        self.stop_count = 0
        self.clone = None
        self.verify_code = 0
        self.scrub_code = 0
        self.files = {"src/main.py": "print('old')\n"}

    async def start(self, config):
        assert config.timeout_seconds == 120

    async def clone_repo(self, source, sha, grant, *, extra_sha):
        assert grant.permission == "contents:read"
        assert grant.token.get_secret_value() == "read-only-fixture"
        self.clone = (source, sha, extra_sha)

    async def exec(self, command, *, timeout=None):
        assert self.gh.grant_revoked
        self.commands.append(command)
        if command.startswith("git rev-parse"):
            return Result(self.scrub_code, b"", b"")
        if command == "make test":
            assert timeout == 900
            return Result(self.verify_code, b"checked", b"")
        if command.startswith("git merge-base --is-ancestor"):
            return Result(0, b"", b"")
        if command == "git write-tree":
            return Result(0, ("c" * 40).encode(), b"")
        if command.startswith("git ls-files --stage -- "):
            return Result(0, b"100644 " + b"a" * 40 + b" 0\tsrc/main.py\n", b"")
        if command.startswith("git ls-files"):
            return Result(0, b"src/main.py", b"")
        if command.startswith("git diff --cached --no-renames --numstat -z"):
            return Result(0, b"1\t1\tsrc/main.py\0", b"")
        assert command.startswith("git diff --quiet"), f"Unexpected command: {command}"
        return Result(0, b"", b"")

    async def read_file(self, path):
        return self.files[path]

    async def write_file(self, path, content):
        self.files[path] = content

    async def diff(self):
        if self.files.get("src/main.py") != "print('old')\n":
            return "--- a/src/main.py\n+++ b/src/main.py\n@@ -1 +1 @@\n-print('old')\n+print('fixed')\n"
        return ""

    async def stop(self):
        self.stop_count += 1


def completion_response(report=None):
    message = {"role": "assistant", "content": report.model_dump_json() if report else ""}
    if report is None:
        message["tool_calls"] = [
            {
                "id": "call",
                "type": "function",
                "function": {"name": "list_files", "arguments": "{}"},
            }
        ]
    return ModelResponse(
        model="gpt-4o-mini",
        choices=[{"message": message}],
        usage={"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
    )


async def setup_run(platform, *, approval=False, byok=False, agent="triage"):
    repo = await platform.register()
    tid = UUID(repo["tenant_id"])
    db = platform.app.state.db
    vault = ProviderKeyVault(db, {"1": b"w" * 32}, "1")
    if byok:
        async with db.tenant_session(tid) as s:
            (await s.get(Tenant, tid)).plan = Plan.PRO
        await vault.put(tid, "openai", SecretStr("tenant-only-key"))
    body = dict(repo_id=repo["id"], agent=agent, number=3, require_approval=approval)
    if agent == "review":
        body["pull_number"] = 3
    queued = await platform.client.post("/api/v1/runs", json=body)
    assert queued.status_code == 201, queued.text
    ref = platform.starter.runs[queued.json()["workflow_id"]]
    if agent == "fix":
        report = FixReport(
            summary="Fixed addition",
            confidence=1,
            patch="",
            files_changed=["src/main.py"],
            verification="skipped",
        )
    elif agent == "triage":
        report = TriageReport(
            summary="Inspect @maintainer",
            confidence=1,
            classification="bug",
            labels=["bug"],
            repro_steps=[],
            root_cause=None,
        )
    else:
        report = ReviewReport(
            summary="Reviewed @maintainer", confidence=1, findings=[], verdict="approve"
        )
    if agent == "fix":
        write_resp = ModelResponse(
            model="gpt-4o-mini",
            choices=[
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call-w",
                                "type": "function",
                                "function": {
                                    "name": "write_file",
                                    "arguments": json.dumps(
                                        {"path": "src/main.py", "content": "print('fixed')\n"}
                                    ),
                                },
                            }
                        ],
                    }
                }
            ],
            usage={"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
        )
        finish_resp = ModelResponse(
            model="gpt-4o-mini",
            choices=[
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call-f",
                                "type": "function",
                                "function": {
                                    "name": "finish",
                                    "arguments": json.dumps(
                                        {
                                            "summary": "Fixed addition",
                                            "confidence": 1.0,
                                            "criteria_evidence": {},
                                        }
                                    ),
                                },
                            }
                        ],
                    }
                }
            ],
            usage={"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
        )
        complete = AsyncMock(side_effect=[write_resp, finish_resp, finish_resp, finish_resp])
    else:
        complete = AsyncMock(side_effect=[completion_response(), completion_response(report)])
    router = LLMRouter(
        ["gpt-4o-mini"],
        key_resolver=vault.resolve,
        completion=complete,
        prices_per_million={"gpt-4o-mini": (Decimal(1), Decimal(2))},
    )
    runner = Runner(platform.github)
    activities = AgentActivities(
        db, lambda i, r: platform.access, lambda: runner, router, sandbox_queue="owner"
    )
    return ref, activities, runner, complete


async def test_activities_and_byok_journal(platform):
    ref, acts, runner, complete = await setup_run(platform, byok=True, approval=True)
    config = await acts.fetch_base_policy(ref)
    assert config == {"queue": "owner", "require_approval": True}
    assert await acts.provision_sandbox_and_clone(ref) == ref
    assert runner.clone == ("https://github.com/acme/project.git", BASE, None)
    assert acts.leases[ref].config.skills[".agents/skills/triage.md"] == "Trusted base instructions"
    await acts.run_agent_loop(ref)
    assert all(c.kwargs["api_key"] == "tenant-only-key" for c in complete.await_args_list)
    assert "Trusted base instructions" in complete.await_args.kwargs["messages"][0]["content"]
    # Triage is read-only, so repository verification is skipped rather than executed.
    assert await acts.run_verify_commands(ref) == "skipped"
    assert "make test" not in runner.commands
    await acts.cleanup_sandbox(ref)
    await acts.cleanup_sandbox(ref)
    assert runner.stop_count == 1 and not acts.leases
    with pytest.raises(PermissionError):
        await acts.execute_write_gate(ref)
    platform.github.permission = "read"
    with pytest.raises(PermissionError):
        await acts.execute_write_gate(ref, "maintainer")
    assert not platform.github.writes
    platform.github.permission = "write"
    await acts.execute_write_gate(ref, "maintainer")
    await acts.execute_write_gate(ref, "maintainer")
    assert platform.github.writes == [
        ("/issues/3/comments", {"body": "Inspect @\u200bmaintainer"}),
        ("/issues/3/labels", {"labels": ["bug"]}),
    ]
    for _ in range(2):
        await acts.record_usage(ref, "DONE")
    path = "/api/v1/runs/" + str(ref.run_id)
    run = (await platform.client.get(path)).json()
    assert run["status"] == "DONE" and run["report"]["classification"] == "bug"
    steps = (await platform.client.get(path + "/steps")).json()
    kinds = [s["kind"] for s in steps]
    assert kinds.count("llm_call") == 2 and "tool_call" in kinds
    assert next(s["output"] for s in steps if s["kind"] == "verify") == {
        "status": "skipped",
        "commands": [],
    }
    assert not any(
        secret in json.dumps(steps) for secret in ["read-only-fixture", "tenant-only-key"]
    )
    total = (await platform.client.get("/api/v1/usage")).json()
    assert total["tokens_in"] == 20 and total["tokens_out"] == 8
    assert (
        Decimal(total["cost_usd"]) == Decimal("0.000036") and Decimal(total["sandbox_seconds"]) > 0
    )


async def test_failed_clone_cleans_up(platform):
    ref, acts, runner, _ = await setup_run(platform)
    await acts.fetch_base_policy(ref)
    runner.scrub_code = 1
    with pytest.raises(PermissionError, match="scrub"):
        await acts.provision_sandbox_and_clone(ref)
    assert platform.github.grant_revoked and not acts.leases and runner.stop_count == 1


async def test_gate_rechecks_registration(platform):
    ref, acts, runner, _ = await setup_run(platform)
    try:
        await acts.fetch_base_policy(ref)
        await acts.provision_sandbox_and_clone(ref)
        await acts.run_agent_loop(ref)
        await acts.run_verify_commands(ref)
        async with acts.db.tenant_session(ref.tenant_id) as s:
            (
                await s.scalar(select(Repository).where(Repository.tenant_id == ref.tenant_id))
            ).enabled = False
        with pytest.raises(PermissionError, match="disabled"):
            await acts.execute_write_gate(ref)
        assert platform.github.writes == []
    finally:
        await acts.cleanup_sandbox(ref)


@pytest.mark.parametrize("failure", [None, "verify", "cancel", "llm"])
async def test_workflow_offline(platform, monkeypatch, failure):
    # Verification failures only apply to code-writing agents such as fix.
    ref, acts, runner, complete = await setup_run(
        platform, approval=True, agent="fix" if failure == "verify" else "triage"
    )
    instance = AgentRunWorkflow()
    calls = []
    if failure == "verify":
        runner.verify_code = 5
    if failure == "llm":
        complete.side_effect = RuntimeError("provider unavailable")

    async def execute(name, *, args, **opts):
        calls.append(name)
        assert opts["start_to_close_timeout"] and opts["schedule_to_close_timeout"]
        if name in {
            "provision_sandbox_and_clone",
            "run_agent_loop",
            "run_verify_commands",
            "cleanup_sandbox",
        }:
            assert opts["task_queue"] == "owner"
        if name == "run_agent_loop" and failure == "cancel":
            raise asyncio.CancelledError
        # Exercise the real SDK payload converter on both sides of the activity boundary.
        converter = DataConverter.default
        method = getattr(acts, name)
        from temporalio import activity

        definition = activity._Definition.must_from_callable(method)
        arguments = await converter.decode(await converter.encode(args), definition.arg_types)
        result = await method(*arguments)
        return (
            await converter.decode(
                await converter.encode([result]),
                [opts["result_type"]] if opts["result_type"] else None,
            )
        )[0]

    async def signal(predicate, timeout):
        assert not predicate() and not acts.leases and not platform.github.writes
        instance.approve_write("maintainer")
        assert predicate()

    monkeypatch.setattr(workflow, "execute_activity", execute)
    monkeypatch.setattr(workflow, "wait_condition", signal)
    async with asyncio.timeout(5):
        if failure:
            with pytest.raises(
                {"verify": (ApplicationError, CompletionGateError), "cancel": asyncio.CancelledError, "llm": RuntimeError}[
                    failure
                ]
            ):
                await instance.run(ref)
        else:
            assert await instance.run(ref) == "DONE"
    assert calls[-1] == "record_usage" and "cleanup_sandbox" in calls
    assert runner.stop_count == 1
    if failure is None:
        assert platform.github.writes
    elif failure == "cancel":
        assert not platform.github.writes
    else:
        # Honest failure: a failed run reports its reason on the triggering issue.
        assert [path for path, _ in platform.github.writes] == ["/issues/3/comments"]
        assert "run failed" in platform.github.writes[0][1]["body"]
    run = (await platform.client.get(f"/api/v1/runs/{ref.run_id}")).json()
    assert run["status"] == ("CANCELED" if failure == "cancel" else "FAILED" if failure else "DONE")
    if not failure:
        assert len(calls) == 7


async def test_workflow_validates_in_temporal_sandbox():
    SandboxedWorkflowRunner().prepare_workflow(
        workflow._Definition.must_from_class(AgentRunWorkflow)
    )


@pytest.mark.parametrize("protected", [".agents/policy.json", ".github/workflows/ci.yml"])
async def test_write_activity_blocks_protected_merge(platform, protected):
    platform.github.policy["agents"]["review"]["autoMerge"] = {"paths": ["**"]}
    ref, acts, runner, _ = await setup_run(platform, agent="review")
    await acts.fetch_base_policy(ref)
    await acts.provision_sandbox_and_clone(ref)
    assert runner.clone[-1] == HEAD
    assert ("GET", "/git/commits/" + HEAD) not in platform.github.requests
    await acts.run_agent_loop(ref)
    await acts.run_verify_commands(ref)
    await acts.cleanup_sandbox(ref)
    platform.github.merge_path = protected
    await acts.execute_write_gate(ref)
    assert [p for p, _ in platform.github.writes] == ["/pulls/3/reviews"]
    steps = (await platform.client.get(f"/api/v1/runs/{ref.run_id}/steps")).json()
    assert "Protected" in steps[-1]["output"]["actions"][-1]["blocked"]


async def test_base_policy_requires_approval_for_manual_run(platform):
    platform.github.policy["agents"]["triage"]["requireWriteApproval"] = True
    ref, activities, _, _ = await setup_run(platform)
    config = await activities.fetch_base_policy(ref)
    assert config["require_approval"]
    await activities.provision_sandbox_and_clone(ref)
    try:
        await activities.run_agent_loop(ref)
        await activities.run_verify_commands(ref)
        with pytest.raises(PermissionError):
            await activities.execute_write_gate(ref)
    finally:
        await activities.cleanup_sandbox(ref)
    assert not platform.github.writes


@pytest.mark.parametrize("agent", ["triage", "review"])
async def test_read_only_agents_post_despite_failing_repository_checks(
    platform, monkeypatch, agent
):
    ref, acts, runner, _ = await setup_run(platform, agent=agent)
    runner.verify_code = 5
    instance = AgentRunWorkflow()

    async def execute(name, *, args, **opts):
        converter = DataConverter.default
        method = getattr(acts, name)
        from temporalio import activity

        definition = activity._Definition.must_from_callable(method)
        arguments = await converter.decode(await converter.encode(args), definition.arg_types)
        result = await method(*arguments)
        return (
            await converter.decode(
                await converter.encode([result]),
                [opts["result_type"]] if opts["result_type"] else None,
            )
        )[0]

    monkeypatch.setattr(workflow, "execute_activity", execute)
    async with asyncio.timeout(5):
        assert await instance.run(ref) == "DONE"
    assert "make test" not in runner.commands
    assert platform.github.writes
    run = (await platform.client.get(f"/api/v1/runs/{ref.run_id}")).json()
    assert run["status"] == "DONE"
    steps = (await platform.client.get(f"/api/v1/runs/{ref.run_id}/steps")).json()
    assert next(s["output"] for s in steps if s["kind"] == "verify")["status"] == "skipped"


async def test_code_writing_fix_still_requires_passing_verification(platform):
    ref, acts, runner, _ = await setup_run(platform, agent="fix")
    runner.verify_code = 5
    await acts.fetch_base_policy(ref)
    await acts.provision_sandbox_and_clone(ref)
    try:
        with pytest.raises(CompletionGateError):
            await acts.run_agent_loop(ref)
        assert "make test" in runner.commands
    finally:
        await acts.cleanup_sandbox(ref)
    assert not platform.github.writes
