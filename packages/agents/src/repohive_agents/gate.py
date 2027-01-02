from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import Literal

from pydantic import Field
from repohive_contracts.core import AgentName, Contract
from repohive_llm.router import TokenBudgetExceeded
from repohive_policy.gates import check_scope
from repohive_policy.loader import BaseConfiguration, commit_sha
from repohive_sandbox.runner import SandboxRunner

from . import completeness
from .completeness import Reviewer
from .contract import TaskContract
from .tools import FinishArgs


class QualityGateError(ValueError):
    """Raised when a code-writing agent produces an empty, no-op, or comment-only patch."""


class CompletionGateError(QualityGateError):
    """Raised when a code-writing agent fails to satisfy the completion gate within budget."""


def _is_comment_or_blank(line: str) -> bool:
    s = line.strip()
    if not s:
        return True
    return s.startswith(("//", "#", "/*", "*", "*/", "--", "<!--", "-->", "'''", '"""'))


def is_substantive_patch(patch: str) -> tuple[bool, str]:
    if not patch or not patch.strip():
        return False, "Agent produced an empty patch (no files were modified)."
    substantive_lines = 0
    for line in patch.splitlines():
        if line.startswith(("+++", "---", "@@", "diff ", "index ", "new file", "deleted file")):
            continue
        if line.startswith(("+", "-")):
            content = line[1:]
            if not _is_comment_or_blank(content):
                substantive_lines += 1
    if substantive_lines == 0:
        return (
            False,
            "Quality gate rejected a no-op or comment/whitespace-only patch (no substantive code changes).",
        )
    return True, ""


class CommandRecord(Contract):
    command: str
    exit_code: int
    output_excerpt: str
    after_last_edit: bool = True


class GateAttempt(Contract):
    attempt: int
    accepted: bool
    reasons: list[str] = Field(default_factory=list)
    files_changed: list[str] = Field(default_factory=list)
    diff_lines: int = 0
    verify_status: Literal["passed", "failed", "skipped"] = "skipped"
    verify_summary: list[dict] = Field(default_factory=list)
    review: dict | None = None


@dataclass(frozen=True)
class GateCommandOutput:
    command: str
    exit_code: int
    output: str


@dataclass(frozen=True)
class GateOutcome:
    accepted: bool
    reasons: tuple[str, ...]
    patch: str
    snapshot: str
    changes: dict[str, str | None]
    file_modes: dict[str, str]
    diff_lines: int
    verify_status: Literal["passed", "failed", "skipped"]
    verify_logs: tuple[GateCommandOutput, ...]
    attempt_record: GateAttempt
    review: dict | None = None


async def evaluate_completion_gate(
    *,
    attempt: int,
    agent: AgentName,
    contract: TaskContract,
    finish_args: FinishArgs,
    runner: SandboxRunner,
    config: BaseConfiguration,
    scope: tuple[str, ...],
    task_key: str | None,
    edits_made: int,
    commands_after_last_edit: list[CommandRecord],
    reviewer: Reviewer | None = None,
    url_fetcher: completeness.UrlFetcher | None = None,
    repo_name: str | None = None,
) -> GateOutcome:
    """Validate actual workspace diff, policy scope, repo verify commands, completeness
    (no placeholders, referenced artifacts real and built), criteria evidence, and an
    independent model review of the diff against every acceptance criterion."""
    reasons: list[str] = []
    review_record: dict | None = None

    if agent == "build":
        if not task_key or (finish_args.task_key and finish_args.task_key != task_key):
            reasons.append(
                f"Build finish task_key must match approved task '{task_key}' "
                f"(got '{finish_args.task_key}')."
            )

    # 1. Ensure git rebase state is clean.
    git_state = await runner.exec(
        f"git merge-base --is-ancestor {config.base_sha} HEAD && "
        "test ! -d .git/rebase-merge && test ! -d .git/rebase-apply"
    )
    if git_state.returncode != 0:
        reasons.append(
            "Repository git state is incomplete (unfinished rebase or detached ancestor mismatch)."
        )

    # 2. Capture diff & snapshot BEFORE running verify so untracked caches (e.g. __pycache__)
    #    created during verify do not pollute the proposed tree, and empty diffs never pass verify.
    patch = await runner.diff()
    snapshot = (await runner.exec("git write-tree")).check().stdout.decode().strip()
    commit_sha(snapshot)
    if contract.requires_substantive_diff:
        ok_diff, diff_reason = is_substantive_patch(patch)
        if not ok_diff:
            reasons.append(diff_reason)

    # 3. Run repository verify commands on the modified tree.
    verify_logs: list[GateCommandOutput] = []
    verify_status: Literal["passed", "failed", "skipped"] = "skipped"
    if not patch.strip() and contract.requires_substantive_diff:
        verify_status = "failed"
    elif config.policy.verify.commands:
        verify_status = "passed"
        for command in config.policy.verify.commands:
            res = await runner.exec(command, timeout=config.policy.verify.timeout_sec)
            out_text = (res.stdout + res.stderr).decode(errors="replace")[:24000]
            verify_logs.append(GateCommandOutput(command, res.returncode, out_text))
            if res.returncode != 0:
                verify_status = "failed"
                excerpt = out_text[-1500:] if len(out_text) > 1500 else out_text
                reasons.append(
                    f"Verification command `{command}` failed (exit {res.returncode}):\n{excerpt}"
                )
                break
        if verify_status == "passed":
            clean = await runner.exec(f"git diff --quiet --no-ext-diff {commit_sha(snapshot)} --")
            if clean.returncode != 0:
                verify_status = "failed"
                reasons.append(
                    "Verification modified tracked files in the working tree. "
                    "Run the build/verify command with run_command so generated artifacts are up to date, "
                    "then call finish again."
                )

    # 5. Inspect changed files, binary files, file modes, and policy scope.
    changes: dict[str, str | None] = {}
    file_modes: dict[str, str] = {}
    diff_lines = 0
    paths: list[str] = []
    if patch.strip():
        stats = (
            await runner.exec(f"git diff --cached --no-renames --numstat -z {config.base_sha} --")
        ).check()
        binary_paths: list[str] = []
        for row in stats.stdout.rstrip(b"\0").split(b"\0"):
            if not row:
                continue
            added, removed, raw = row.split(b"\t", 2)
            p = raw.decode()
            paths.append(p)
            if added == b"-" or removed == b"-":
                binary_paths.append(p)
            else:
                diff_lines += int(added) + int(removed)
        if binary_paths:
            reasons.append(f"Binary file modifications are not allowed: {', '.join(binary_paths)}")
        else:
            try:
                check_scope(config.policy, agent, paths, diff_lines, task_scope=scope)
            except PermissionError as exc:
                reasons.append(f"Policy scope violation: {exc}")
            else:
                for p in paths:
                    entry = (
                        (await runner.exec("git ls-files --stage -- " + shlex.quote(p)))
                        .check()
                        .stdout
                    )
                    if entry:
                        mode = entry.split(b" ", 1)[0].decode()
                        if mode not in {"100644", "100755"}:
                            reasons.append(f"Unsupported file mode '{mode}' for '{p}'.")
                            continue
                        file_modes[p] = mode
                    changes[p] = await runner.read_file(p) if entry else None

    # 6. Check evidence for issue/task acceptance criteria.
    reasons.extend(completeness.check_criteria_evidence(contract, finish_args.criteria_evidence))

    # 6b. Completeness: reject placeholder/stub/TODO deliverables, missing or fake generated
    #     artifacts, and criteria that can be checked deterministically (size limits, tests).
    if patch.strip() and changes:
        base = await completeness.base_contents(runner, config.base_sha, sorted(changes))
        reasons.extend(completeness.find_placeholder_markers(patch, base))
        reasons.extend(await completeness.check_referenced_artifacts(runner, contract, changes))
        reasons.extend(completeness.check_criteria_deterministically(contract, changes))
        reasons.extend(
            await completeness.check_runtime_urls(runner, changes, url_fetcher, repo_name)
        )
        if (
            completeness.task_involves_build(contract)
            and config.policy.verify.commands
            and verify_status != "passed"
            and not any("Verification" in r for r in reasons)
        ):
            reasons.append(
                "This task involves build or generated artifacts, so repository verification "
                "must run and pass on the changed tree."
            )

    # 6c. Independent model review of the diff against every acceptance criterion.
    if not reasons and patch.strip() and changes and contract.requires_substantive_diff:
        if reviewer is None:
            reasons.append(
                "Independent completion review is not configured; cannot accept the change."
            )
        else:
            verify_text = (
                "\n\n".join(
                    f"$ {log.command}\nexit {log.exit_code}\n{log.output[-3000:]}"
                    for log in verify_logs
                )
                or f"verify status: {verify_status}"
            )
            try:
                review = await reviewer(contract, patch, changes, verify_text)
            except TokenBudgetExceeded:
                # No budget left for a review call (e.g. budget-exhausted salvage). The
                # deterministic completeness checks above still applied.
                review_record = {"skipped": "token budget exhausted before independent review"}
            except Exception as exc:  # review failure must not silently pass
                reasons.append(
                    f"Independent completion review could not be completed: {type(exc).__name__}: {exc}"
                )
            else:
                review_record = review.model_dump(mode="json")
                reasons.extend(completeness.review_reasons(contract, review))

    # 7. Require at least one verification or sandbox command after the last file edit when no
    #    repository verify commands are configured.
    if edits_made > 0 and not config.policy.verify.commands and not commands_after_last_edit:
        reasons.append(
            "No test, build, or measurement command was run after your last file edit. "
            "Run a command to verify your changes before calling finish."
        )

    accepted = len(reasons) == 0
    verify_summary = [
        {
            "command": log.command,
            "exit_code": log.exit_code,
            "output_excerpt": log.output[-800:] if len(log.output) > 800 else log.output,
        }
        for log in verify_logs
    ]
    attempt_record = GateAttempt(
        attempt=attempt,
        accepted=accepted,
        reasons=reasons,
        files_changed=sorted(paths),
        diff_lines=diff_lines,
        verify_status=verify_status,
        verify_summary=verify_summary,
        review=review_record,
    )
    return GateOutcome(
        accepted=accepted,
        reasons=tuple(reasons),
        patch=patch,
        snapshot=snapshot,
        changes=changes,
        file_modes=file_modes,
        diff_lines=diff_lines,
        verify_status=verify_status,
        verify_logs=tuple(verify_logs),
        attempt_record=attempt_record,
        review=review_record,
    )
