from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import TypeAdapter
from repohive_agents import AGENTS, AgentLoopOrchestrator, ApprovedTask
from repohive_agents.definition import writes_code
from repohive_agents.orchestrator import is_substantive_patch, verify_proposal
from repohive_billing import UsageMeter, admit_run
from repohive_contracts import AgentName, RepoEnvironment, RepoPolicy, RunStatus
from repohive_contracts.workflow import JournalSeq, RunRef
from repohive_db import (
    AgentRun,
    Database,
    GithubInstallation,
    PlanBoard,
    PlanItem,
    Repository,
    RunStep,
    WebhookDelivery,
    WorkspaceSettings,
    WriteActionReceipt,
    tenant_has_byok,
)
from repohive_db.alerts import send_incident_alert
from repohive_github import GitHubBaseReader, GitHubWriteGate, RepoAccess
from repohive_llm import LLMRouter, Usage
from repohive_llm.router import DEFAULT_RUN_TOKEN_BUDGET, default_run_token_budget
from repohive_policy import BaseConfiguration, load_configuration
from repohive_policy.gates import enabled
from repohive_sandbox import SandboxRunner
from sqlalchemy import select
from temporalio import activity


def scoped(s, model):
    return select(model).where(model.tenant_id == s.info["tenant_id"])


async def get_step(s, ref, seq):
    return await s.scalar(
        scoped(s, RunStep).where(RunStep.run_id == ref.run_id, RunStep.seq == seq)
    )


async def save_step(s, ref, seq, kind, output, inputs=None, tokens=0):
    step = await get_step(s, ref, seq)
    if step is None:
        step = RunStep(
            tenant_id=ref.tenant_id, run_id=ref.run_id, seq=seq, kind=kind, input=inputs or {}
        )
        s.add(step)
    step.output, step.cost_tokens = output, tokens
    return step


async def run_row(s, ref, *, for_update=False, allow_canceled=False):
    query = scoped(s, AgentRun).where(AgentRun.id == ref.run_id)
    if for_update:
        query = query.with_for_update()
    run = (await s.scalars(query)).one()
    if run.status == RunStatus.CANCELED and not allow_canceled:
        raise PermissionError("Run canceled")
    return run


@dataclass
class SandboxLease:
    runner: SandboxRunner
    config: BaseConfiguration


class AgentActivities:
    def __init__(
        self,
        database: Database,
        repo_access: Callable[[GithubInstallation, Repository], RepoAccess],
        runner_factory: Callable[[], SandboxRunner],
        router: LLMRouter,
        *,
        sandbox_queue: str,
        self_hosted: bool = False,
        runner_for_tenant: Callable[[UUID], Awaitable[SandboxRunner]] | None = None,
        secret_key: str = "",
        dashboard_url: str = "https://platform.repohive.stashdev.com",
        default_token_budget: int = DEFAULT_RUN_TOKEN_BUDGET,
    ):
        self.db, self.repo_access = database, repo_access
        self.runner_factory, self.router = runner_factory, router
        self.sandbox_queue, self.self_hosted = sandbox_queue, self_hosted
        self.runner_for_tenant = runner_for_tenant
        self.secret_key = secret_key
        self.dashboard_url = dashboard_url.rstrip("/")
        self.default_token_budget = default_token_budget
        self.leases: dict[RunRef, SandboxLease] = {}

    async def _access(self, s, run):
        repo = (await s.scalars(scoped(s, Repository).where(Repository.id == run.repo_id))).one()
        install = (
            await s.scalars(
                scoped(s, GithubInstallation).where(GithubInstallation.id == repo.installation_id)
            )
        ).one()
        if not repo.enabled or install.suspended_at:
            raise PermissionError("Repository or installation disabled")
        return self.repo_access(install, repo)

    async def _task(self, s, run):
        if run.agent != "build":
            return None
        item = await s.scalar(
            scoped(s, PlanItem)
            .join(PlanBoard, PlanItem.board_id == PlanBoard.id)
            .where(PlanItem.id == run.task_id, PlanBoard.repo_id == run.repo_id)
        )
        if not item or item.status != "approved":
            raise PermissionError("Build task is not approved")
        if item.depends_on:
            completed = await s.scalars(
                scoped(s, PlanItem)
                .where(PlanItem.board_id == item.board_id, PlanItem.status == "done")
                .with_only_columns(PlanItem.key)
            )
            if set(item.depends_on) - set(completed):
                raise PermissionError("Build task has unfinished dependencies")
        return ApprovedTask(item.key, tuple(item.file_scope))

    @activity.defn
    async def fetch_base_policy(self, ref: RunRef) -> dict:
        async with self.db.tenant_session(ref.tenant_id) as s:
            byok = await tenant_has_byok(s)
            run = await admit_run(s, ref.run_id, byok=byok, is_self_hosted=self.self_hosted)
            access = await self._access(s, run)
            context = (await get_step(s, ref, JournalSeq.DISPATCH)).input
            config = await load_configuration(GitHubBaseReader(access, run.base_sha))
            rule = enabled(config.policy, TypeAdapter(AgentName).validate_python(run.agent))
            require_approval = rule.require_write_approval or bool(context.get("require_approval"))
            await self._task(s, run)
            await save_step(
                s,
                ref,
                JournalSeq.BASE_POLICY,
                "base_policy",
                dict(
                    base_sha=config.base_sha,
                    policy=config.policy.model_dump(mode="json"),
                    environment=config.environment.model_dump(mode="json"),
                    skills=config.skills,
                    byok=byok,
                    require_approval=require_approval,
                    repository_id=access.repository_id,
                    installation_id=access.installation_id,
                ),
            )
        return {
            "queue": self.sandbox_queue,
            "require_approval": require_approval,
        }

    @activity.defn
    async def provision_sandbox_and_clone(self, ref: RunRef) -> RunRef:
        if ref in self.leases:
            raise RuntimeError("Run already owns a sandbox")
        async with self.db.tenant_session(ref.tenant_id) as s:
            run = await run_row(s, ref)
            access = await self._access(s, run)
            info = (await get_step(s, ref, JournalSeq.BASE_POLICY)).output
            context = (await get_step(s, ref, JournalSeq.DISPATCH)).input
            config = BaseConfiguration(
                run.base_sha,
                RepoPolicy.model_validate(info["policy"]),
                RepoEnvironment.model_validate(info["environment"]),
                info["skills"],
            )
            started = datetime.now(UTC)
            await save_step(
                s,
                ref,
                JournalSeq.CHECKOUT,
                "checkout",
                {
                    "started": started.isoformat(),
                    "max_seconds": min(config.environment.timeout_seconds, 1800),
                },
            )
        runner = (
            await self.runner_for_tenant(ref.tenant_id)
            if self.runner_for_tenant is not None
            else self.runner_factory()
        )
        self.leases[ref] = SandboxLease(runner, config)
        try:
            await runner.start(config.environment)
            async with access.tokens.clone_grant(
                access.installation_id, access.repository_id, access.full_name
            ) as grant:
                await runner.clone_repo(
                    f"https://github.com/{access.full_name}.git",
                    run.base_sha,
                    grant,
                    extra_sha=context.get("head_sha")
                    if run.agent in {"review", "rebase"}
                    else None,
                )
            # The grant has been revoked. Check the isolated checkout before any repo commands execute.
            check = await runner.exec(
                'git rev-parse --git-dir >/dev/null && test -z "$(git remote)" && '
                "! git config --get-regexp '^(credential\\.|http\\..*extraheader)' >/dev/null && "
                'test ! -e "$HOME/.git-credentials" && test ! -e "$HOME/.netrc"'
            )
            if check.returncode:
                raise PermissionError("Checkout credential scrub check failed")
        except BaseException:
            await self.cleanup_sandbox(ref)
            raise
        return ref

    @activity.defn
    async def run_agent_loop(self, ref: RunRef) -> None:
        lease = self.leases[ref]
        async with self.db.tenant_session(ref.tenant_id) as s:
            run = await run_row(s, ref)
            if run.delivery_id is not None:
                delivery = await s.get(WebhookDelivery, run.delivery_id)
                if delivery is not None and delivery.status == "queued":
                    delivery.status = "running"
            task = await self._task(s, run)
            context = (await get_step(s, ref, JournalSeq.DISPATCH)).input
            byok = (await get_step(s, ref, JournalSeq.BASE_POLICY)).output["byok"]
            repo_row = await s.get(Repository, run.repo_id)
            repo_full_name = repo_row.full_name if repo_row is not None else None
            ws = await s.get(WorkspaceSettings, ref.tenant_id)
            ws_budget = getattr(ws, "run_token_budget", None) if ws else None
            ws_model = ws.default_model if ws else None
        token_budget = ws_budget or max(
            self.default_token_budget, default_run_token_budget(ws_model)
        )
        seq = JournalSeq.CHECKOUT

        async def journal(kind, inputs, output, tokens):
            nonlocal seq
            if seq >= JournalSeq.PROPOSAL - 1:
                return
            seq += 1
            async with self.db.tenant_session(ref.tenant_id) as s:
                await save_step(s, ref, seq, kind, output, inputs, tokens)

        usage = Usage()
        output: dict = {}
        err_cls: str | None = None
        err_msg: str | None = None
        used_model: str | None = ws_model
        try:
            async with asyncio.timeout(min(1800, lease.config.environment.timeout_seconds)):
                proposal = await AgentLoopOrchestrator(
                    self.router, lease.runner, token_budget=token_budget
                ).run_prepared(
                    agent=run.agent,
                    tenant_id=ref.tenant_id,
                    config=lease.config,
                    request=context["request"],
                    head_sha=context.get("head_sha"),
                    task=task,
                    byok=byok,
                    journal=journal,
                    usage=usage,
                    repo_name=repo_full_name,
                )
            used_model = proposal.model or ws_model
            output = dict(
                report=proposal.report.model_dump(mode="json"),
                snapshot=proposal.snapshot,
                changes=proposal.changes,
                file_modes=proposal.file_modes,
                model=used_model,
                contract=proposal.contract,
                attempts=list(proposal.attempts),
                evidence=proposal.evidence,
                model_warning=proposal.model_warning,
            )
        except BaseException as exc:
            err_cls = type(exc).__name__
            err_msg = str(exc)[:1000]
            output["error"] = err_msg
            output["error_class"] = err_cls
            raise
        finally:
            async with self.db.tenant_session(ref.tenant_id) as s:
                r_row = await run_row(s, ref, allow_canceled=True)
                if used_model:
                    r_row.model = used_model
                if err_cls:
                    r_row.error_class = err_cls
                    r_row.error_message = err_msg
                await save_step(
                    s,
                    ref,
                    JournalSeq.PROPOSAL,
                    "agent_loop",
                    {
                        **output,
                        "usage": dict(
                            prompt_tokens=usage.prompt_tokens,
                            completion_tokens=usage.completion_tokens,
                            cost_usd=str(usage.cost_usd),
                            source="byok",
                        ),
                    },
                )

    @activity.defn
    async def run_verify_commands(self, ref: RunRef) -> str:
        lease = self.leases[ref]
        async with self.db.tenant_session(ref.tenant_id) as s:
            run = await run_row(s, ref, for_update=True)
            run.status = RunStatus.VERIFYING
            proposal = (await get_step(s, ref, JournalSeq.PROPOSAL)).output
            agent = run.agent
        if writes_code(AGENTS[agent]):
            patch_str = str(proposal.get("patch") or (proposal.get("report") or {}).get("patch") or "")
            changes_map = proposal.get("changes") or {}
            ok_patch, patch_reason = is_substantive_patch(patch_str)
            if not changes_map or not ok_patch:
                status = "failed"
                results = [
                    type(
                        "_GateFail",
                        (),
                        {
                            "command": "completion_gate:substantive_diff",
                            "exit_code": 1,
                            "output": patch_reason or "No modified files in proposal.",
                        },
                    )()
                ]
            else:
                status, results = await verify_proposal(
                    lease.runner, lease.config, proposal["snapshot"]
                )
        else:
            # Read-only agents never change the tree, so repository checks describe the
            # existing code rather than the proposal. Skip them and let the write gate post.
            status, results = "skipped", []
        async with self.db.tenant_session(ref.tenant_id) as s:
            run = await run_row(s, ref)
            report = proposal["report"].copy()
            if "verification" in report:
                report["verification"] = status
            run.report = AGENTS[run.agent].report.model_validate(report).model_dump(mode="json")
            await save_step(
                s,
                ref,
                JournalSeq.VERIFY,
                "verify",
                {"status": status, "commands": [asdict(r) for r in results]},
            )
            base_info = await get_step(s, ref, JournalSeq.BASE_POLICY)
            if (
                self.secret_key
                and status != "failed"
                and base_info is not None
                and base_info.output
                and base_info.output.get("require_approval")
            ):
                await send_incident_alert(
                    s,
                    ref.tenant_id,
                    "approval_required",
                    f"Approval Required for {run.agent} Run",
                    f"Run {run.id} passed verification and is awaiting maintainer approval.",
                    secret_key=self.secret_key,
                )
        return status

    @activity.defn
    async def execute_write_gate(self, ref: RunRef, approver: str | None = None) -> None:
        async with self.db.tenant_session(ref.tenant_id) as s:
            run = await run_row(s, ref)
            context = (await get_step(s, ref, JournalSeq.DISPATCH)).input
            info = (await get_step(s, ref, JournalSeq.BASE_POLICY)).output
            verification = (await get_step(s, ref, JournalSeq.VERIFY)).output["status"]
            if verification not in {"passed", "skipped"} or (
                info["require_approval"] and not approver
            ):
                raise PermissionError("Write requires verification and any requested approval")
            previous = await get_step(s, ref, JournalSeq.WRITE)
            if previous:
                if previous.output["state"] == "complete":
                    return
                raise RuntimeError("Prior GitHub write needs reconciliation")
            proposal = (await get_step(s, ref, JournalSeq.PROPOSAL)).output
            access = await self._access(s, run)
            task = await self._task(s, run)

        async def authorized():
            async with self.db.tenant_session(ref.tenant_id) as s:
                current = await self._access(s, await run_row(s, ref))
                if (
                    current.repository_id != info["repository_id"]
                    or current.installation_id != info["installation_id"]
                ):
                    return False
                if task != await self._task(s, run):
                    return False
            if info["require_approval"] and (not approver or not await current.can_push(approver)):
                return False
            return not context.get("actor") or await current.can_push(context["actor"])

        if not await authorized():
            raise PermissionError("Write authorization revoked")
        spec = AGENTS[run.agent]
        gate = await GitHubWriteGate.from_base(
            GitHubBaseReader(access, run.base_sha),
            run.agent,
            spec.report.model_validate(run.report),
            run.id,
            authorized,
            task_scope=task.file_scope if task else (),
        )
        _, actions = spec.finish(
            gate.report.model_dump(),
            bool(proposal["changes"]),
            verification,
            bool(enabled(gate.config.policy, run.agent).auto_merge),
        )
        number = context.get("number")
        outcomes = []
        pushed_commit: str | None = None
        receipts: list[dict] = []
        # The unique journal slot is committed before the first external side effect.
        # Concurrent deliveries cannot both claim it, even on SQLite.
        async with self.db.tenant_session(ref.tenant_id) as s:
            (await run_row(s, ref, for_update=True)).status = RunStatus.WRITING
            s.add(
                RunStep(
                    tenant_id=ref.tenant_id,
                    run_id=ref.run_id,
                    seq=JournalSeq.WRITE,
                    kind="github_write",
                    input={"approver": approver},
                    output={"state": "started", "actions": []},
                )
            )

        for action in actions:
            kind = action.kind
            async with self.db.tenant_session(ref.tenant_id) as s:
                await save_step(
                    s,
                    ref,
                    JournalSeq.WRITE,
                    "github_write",
                    {"state": "started", "pending": kind, "actions": outcomes},
                )
            outcome = {"action": kind}
            if kind == "comment" and number:
                await gate.comment(number, gate.report.summary)
            elif kind == "add_labels" and number:
                await gate.labels(number, add=action.values["labels"])
            elif kind == "commit_files":
                pushed_commit = await gate.commit_files(
                    proposal["changes"], file_modes=proposal["file_modes"]
                )
            elif kind == "open_pr":
                opened = await gate.open_pr(
                    context["base_branch"], action.values["title"], gate.report.summary
                )
                pr_num = (opened or {}).get("number")
                pr_html = (opened or {}).get("html_url")
                if pr_html or pr_num:
                    async with self.db.tenant_session(ref.tenant_id) as s:
                        r_row = await run_row(s, ref, allow_canceled=True)
                        if pr_html:
                            r_row.pr_url = pr_html
                        if r_row.task_id is not None:
                            item = await s.get(PlanItem, r_row.task_id)
                            if item is not None:
                                if pr_num:
                                    item.pr_number = pr_num
                                if pr_html:
                                    item.pr_url = pr_html
                receipts.append(
                    dict(
                        action_type="pr_opened",
                        pr_number=pr_num,
                        branch_name=gate.branch,
                        head_sha=pushed_commit or gate._commit,
                    )
                )
                if number and pr_html and run.agent in {"fix", "build", "bump_deps"}:
                    changed_files = sorted((proposal.get("changes") or {}).keys())
                    files_bullet = ", ".join(f"`{p}`" for p in changed_files[:10])
                    if len(changed_files) > 10:
                        files_bullet += f" (+{len(changed_files) - 10} more)"
                    issue_note = (
                        f"RepoHive `{run.agent}` opened PR #{pr_num}: {pr_html}\n\n"
                        f"**Summary:** {gate.report.summary}\n"
                        f"**Files changed ({len(changed_files)}):** {files_bullet or 'none'}\n"
                        f"**Verification:** {verification}"
                    )
                    try:
                        await gate.comment(number, issue_note)
                    except Exception:
                        pass
            elif kind == "update_rebased_pr":
                target_ref = await gate.update_rebased_pr(number, context["head_sha"])
                receipts.append(
                    dict(
                        action_type="commit_pushed",
                        pr_number=number,
                        branch_name=target_ref if isinstance(target_ref, str) else None,
                        head_sha=pushed_commit or gate._commit,
                    )
                )
            elif kind == "review":
                await gate.review(number, context["head_sha"])
            elif kind == "evaluate_merge":
                try:
                    merged = await gate.merge(number, expected_head=context["head_sha"])
                except PermissionError as exc:
                    outcome["blocked"] = str(exc)
                else:
                    if not isinstance(merged, dict) or merged.get("merged", True):
                        receipts.append(
                            dict(
                                action_type="pr_merged",
                                pr_number=number,
                                branch_name=None,
                                head_sha=context.get("head_sha"),
                                merge_commit_sha=(merged or {}).get("sha")
                                if isinstance(merged, dict)
                                else None,
                            )
                        )
            elif kind == "save_plan":
                board_id, saved_tasks = await self._save_plan(
                    ref, run, number, action.values["tasks"], issue_title=context.get("issue_title")
                )
                if number:
                    lines = [
                        f"### RepoHive Plan ({len(saved_tasks)} tasks)",
                        "",
                        *[
                            f"- [ ] **{t['key']}**: {t['title']}"
                            + (f" *(depends on: {', '.join(t['depends_on'])})*" if t.get("depends_on") else "")
                            for t in saved_tasks
                        ],
                        "",
                        f"Review and approve tasks on the [Plan & Build Board]({self.dashboard_url}/dashboard/plans?board={board_id}), "
                        "then click **Run Build** or comment `/build` here.",
                    ]
                    try:
                        await gate.comment(number, "\n".join(lines))
                    except Exception:
                        pass
            elif kind == "handoff":
                outcome["suggested_agent"] = action.values["agent"]
            elif number is None and kind in {"comment", "add_labels"}:
                outcome["skipped"] = "No issue target"
            outcomes.append(outcome)
        # A pushed branch whose PR was never opened is still a repository write.
        if pushed_commit and not receipts:
            receipts.append(
                dict(
                    action_type="commit_pushed",
                    pr_number=None,
                    branch_name=gate.branch,
                    head_sha=pushed_commit,
                )
            )
        async with self.db.tenant_session(ref.tenant_id) as s:
            await self._record_receipts(s, ref, run, receipts)
            await save_step(
                s, ref, JournalSeq.WRITE, "github_write", {"state": "complete", "actions": outcomes}
            )

    async def _record_receipts(self, s, ref, run, receipts: list[dict]) -> None:
        """Persist rollback receipts for successful GitHub writes (idempotent per run/action)."""
        if not receipts:
            return
        repo = (await s.scalars(scoped(s, Repository).where(Repository.id == run.repo_id))).one()
        for receipt in receipts:
            existing = await s.scalar(
                scoped(s, WriteActionReceipt).where(
                    WriteActionReceipt.run_id == ref.run_id,
                    WriteActionReceipt.action_type == receipt["action_type"],
                )
            )
            if existing is not None:
                continue
            s.add(
                WriteActionReceipt(
                    tenant_id=ref.tenant_id,
                    run_id=ref.run_id,
                    repo_id=repo.id,
                    repo_full_name=repo.full_name,
                    base_sha=run.base_sha,
                    status="active",
                    **receipt,
                )
            )
        await s.flush()

    async def _save_plan(self, ref, run, number, tasks, *, issue_title: str | None = None):
        async with self.db.tenant_session(ref.tenant_id) as s:
            repo = (await s.scalars(scoped(s, Repository).where(Repository.id == run.repo_id))).one()
            repo_name = repo.full_name.split("/")[-1]
            parts = [p for p in re.split(r"[^A-Za-z0-9]+", repo_name) if p]
            prefix = (
                "".join(p[0].upper() for p in parts[:4])
                if len(parts) >= 2
                else (parts[0][:3].upper() if parts else "TASK")
            )
            key_map: dict[str, str] = {}
            normalized_tasks: list[dict] = []
            for idx, task in enumerate(tasks, start=1):
                orig = str(task.get("key") or f"task-{idx}")
                if re.fullmatch(r"(?i)(task[-_ ]?\d+|t[-_ ]?\d+|\d+)", orig):
                    new_key = f"{prefix}-{idx}"
                else:
                    new_key = orig
                key_map[orig] = new_key
            for idx, task in enumerate(tasks, start=1):
                orig = str(task.get("key") or f"task-{idx}")
                deps = [key_map.get(str(d), str(d)) for d in (task.get("depends_on") or [])]
                normalized_tasks.append(
                    {
                        "key": key_map[orig],
                        "title": str(task["title"]),
                        "file_scope": list(task["file_scope"]),
                        "depends_on": deps,
                    }
                )

            board = await s.scalar(
                scoped(s, PlanBoard).where(
                    PlanBoard.repo_id == run.repo_id, PlanBoard.issue_number == number
                )
            )
            if board is None:
                board = PlanBoard(
                    tenant_id=ref.tenant_id,
                    repo_id=run.repo_id,
                    issue_number=number,
                    issue_title=issue_title,
                    plan_run_id=run.id,
                )
                s.add(board)
                await s.flush()
            else:
                if issue_title:
                    board.issue_title = issue_title
                board.plan_run_id = run.id
                old_items = (
                    await s.scalars(scoped(s, PlanItem).where(PlanItem.board_id == board.id))
                ).all()
                for oi in old_items:
                    await s.delete(oi)
                await s.flush()

            for index, task in enumerate(normalized_tasks):
                s.add(
                    PlanItem(
                        tenant_id=ref.tenant_id,
                        board_id=board.id,
                        position=index,
                        status="proposed",
                        **task,
                    )
                )
            await s.flush()
            return board.id, normalized_tasks

    @activity.defn
    async def cleanup_sandbox(self, ref: RunRef) -> None:
        lease = self.leases.get(ref)
        if lease:
            await lease.runner.stop()
            async with self.db.tenant_session(ref.tenant_id) as s:
                await save_step(
                    s,
                    ref,
                    JournalSeq.CLEANUP,
                    "cleanup",
                    {"stopped": datetime.now(UTC).isoformat()},
                )
            self.leases.pop(ref, None)

    @activity.defn
    async def record_usage(
        self,
        ref: RunRef,
        status: str,
        error_class: str | None = None,
        error_message: str | None = None,
    ) -> None:
        issue_number: int | None = None
        fail_agent: str | None = None
        fail_reason: str | None = None
        access = None
        async with self.db.tenant_session(ref.tenant_id) as s:
            run = await run_row(s, ref, for_update=True, allow_canceled=True)
            if run.finished_at:
                return
            now = datetime.now(UTC)
            checkout = await get_step(s, ref, JournalSeq.CHECKOUT)
            seconds = Decimal(0)
            if checkout:
                cleanup = await get_step(s, ref, JournalSeq.CLEANUP)
                stop = datetime.fromisoformat(cleanup.output["stopped"]) if cleanup else now
                elapsed = (
                    stop - datetime.fromisoformat(checkout.output["started"])
                ).total_seconds()
                seconds = Decimal(str(max(0, min(elapsed, checkout.output["max_seconds"]))))
            loop = await get_step(s, ref, JournalSeq.PROPOSAL)
            usage = dict(loop.output["usage"]) if loop else {}
            usage["cost_usd"] = Decimal(usage.get("cost_usd", 0))
            await UsageMeter(s).record(run.id, "final", runs=1, sandbox_seconds=seconds, **usage)
            run.status, run.finished_at = RunStatus(status), now
            if run.delivery_id is not None:
                delivery = await s.get(WebhookDelivery, run.delivery_id)
                if delivery is not None:
                    if status == "DONE":
                        delivery.status = "processed"
                        delivery.error_message = None
                    elif status == "FAILED":
                        delivery.status = "failed"
                        delivery.error_message = (error_message or run.error_message or "Run failed")[:500]
                    elif status == "CANCELED":
                        delivery.status = "canceled"

            if status == "FAILED":
                final_cls = error_class or run.error_class or (
                    (loop.output or {}).get("error_class") if loop else None
                )
                final_msg = error_message or run.error_message or (
                    (loop.output or {}).get("error") if loop else None
                ) or "Agent run failed without an error message."
                run.error_class = final_cls
                run.error_message = final_msg
                if run.report is None:
                    run.report = {
                        "summary": f"Run failed ({final_cls or 'Error'}): {final_msg}",
                        "error_class": final_cls,
                        "error_message": final_msg,
                    }
                elif isinstance(run.report, dict):
                    run.report = {
                        **run.report,
                        "error_class": final_cls,
                        "error_message": final_msg,
                    }
                if run.task_id is not None:
                    t_item = await s.get(PlanItem, run.task_id)
                    if t_item is not None and t_item.status == "in_progress":
                        t_item.status = "failed"
                fail_agent = run.agent
                fail_reason = f"{final_cls}: {final_msg}" if final_cls else final_msg
                dispatch_step = await get_step(s, ref, JournalSeq.DISPATCH)
                if dispatch_step and isinstance(dispatch_step.input, dict):
                    num = dispatch_step.input.get("number")
                    if isinstance(num, int):
                        issue_number = num
                try:
                    access = await self._access(s, run)
                except Exception:
                    access = None
                if self.secret_key:
                    await send_incident_alert(
                        s,
                        ref.tenant_id,
                        "run_failed",
                        f"Agent Run Failed ({run.agent})",
                        f"Run {run.id} for agent '{run.agent}' failed: {fail_reason}",
                        secret_key=self.secret_key,
                    )
        if status == "FAILED" and access is not None and issue_number is not None and fail_reason:
            try:
                await access.post(
                    f"/issues/{issue_number}/comments",
                    json={
                        "body": (
                            f"RepoHive `{fail_agent}` run failed: **{fail_reason}**\n\n"
                            f"Inspect logs and steps at {self.dashboard_url}/dashboard/runs/{ref.run_id}."
                        )
                    },
                    issues="write",
                )
            except Exception as exc:
                activity.logger.warning(
                    "Could not post failure comment for run %s: %s: %s",
                    ref.run_id,
                    type(exc).__name__,
                    str(exc)[:300],
                )
