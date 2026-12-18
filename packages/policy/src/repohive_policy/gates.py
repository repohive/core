from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache

from repohive_contracts.config import AgentPolicy, RepoPolicy
from repohive_contracts.core import AgentName
from wcmatch import glob

from .loader import commit_sha


def safe_path(path: str) -> str:
    parts = path.split("/")
    if (
        any(p in ("", ".", "..") or p.casefold() == ".git" for p in parts)
        or "\\" in path
        or any(not c.isprintable() for c in path)
    ):
        raise ValueError("Invalid repository path")
    return path


@lru_cache(maxsize=1024)
def _pattern(pattern: str) -> glob.WcMatcher:
    return glob.compile(
        pattern.removeprefix("/"), flags=glob.GLOBSTAR | glob.DOTMATCH | glob.FORCEUNIX
    )


def matches(path: str, patterns: Sequence[str]) -> bool:
    safe_path(path)
    included = False
    for pattern in patterns:
        negated = pattern.startswith("!")
        if _pattern(pattern.removeprefix("!")).match(path):
            included = not negated
    return included


def enabled(policy: RepoPolicy, agent: AgentName) -> AgentPolicy:
    rule = policy.agents.get(agent)
    if rule is None or not rule.enabled:
        raise PermissionError("Agent disabled by base policy")
    return rule


def check_scope(
    policy: RepoPolicy,
    agent: AgentName,
    paths: Sequence[str],
    diff_lines: int,
    *,
    merge: bool = False,
    task_scope: Sequence[str] = (),
) -> None:
    rule = enabled(policy, agent)
    if not paths or diff_lines < 0:
        raise PermissionError("Missing change evidence")
    if len(set(paths)) > min(
        policy.max_files_changed, rule.max_files_changed or policy.max_files_changed
    ):
        raise PermissionError("File limit exceeded")
    if diff_lines > min(policy.max_diff_lines, rule.max_diff_lines or policy.max_diff_lines):
        raise PermissionError("Diff limit exceeded")
    allow = rule.allow
    if merge and rule.auto_merge and not allow:
        allow = rule.auto_merge.paths
    for path in paths:
        if (
            not matches(path, allow)
            or matches(path, rule.deny)
            or (agent == "build" and not matches(path, task_scope))
        ):
            raise PermissionError("Path outside authorized scope")


@dataclass(frozen=True)
class MergeEvidence:
    head_sha: str
    reviewed_sha: str
    approved: bool
    maintainer: bool
    planned: bool
    changed_paths: tuple[str, ...]
    diff_lines: int
    checks: Mapping[str, str]


class AutoMergeGate:
    @staticmethod
    def require(policy: RepoPolicy, agent: AgentName, evidence: MergeEvidence) -> None:
        rules = enabled(policy, agent).auto_merge
        if not rules:
            raise PermissionError("Auto-merge disabled")
        if not evidence.approved or commit_sha(evidence.head_sha) != evidence.reviewed_sha:
            raise PermissionError("Current head needs an approved review")
        if not (
            (rules.authors != "planned" and evidence.maintainer)
            or (rules.authors != "maintainers" and evidence.planned)
        ):
            raise PermissionError("Author outside merge policy")
        check_scope(policy, agent, evidence.changed_paths, evidence.diff_lines, merge=True)
        for path in evidence.changed_paths:
            if path.casefold().split("/")[0] in (".github", ".agents") or not matches(
                path, rules.paths
            ):
                raise PermissionError("Protected or ineligible merge path")
        if any(evidence.checks.get(check) != "success" for check in rules.require_checks):
            raise PermissionError("Required check missing or unsuccessful")


EVENT_AGENTS: dict[str, AgentName] = {
    "issues": "triage",
    "pull_request": "review",
    "pull_request_review": "review",
    "push": "review",
}


def authorize_trigger(
    policy: RepoPolicy,
    *,
    kind: str,
    value: str,
    login: str,
    association: str,
    live_permission: str,
    bot: bool,
    fork: bool,
) -> AgentName:
    rules = policy.triggers
    if (
        bot
        or fork
        or live_permission not in {"admin", "maintain", "write"}
        or association not in rules.author_associations
        or (
            rules.allowed_actors
            and login.casefold() not in {a.casefold() for a in rules.allowed_actors}
        )
    ):
        raise PermissionError("Actor cannot trigger an agent")
    if kind == "command":
        command = value.strip()
        agent = rules.commands.get(command)
        if agent is None and command.startswith("/repohive "):
            agent = rules.commands.get("/" + command.removeprefix("/repohive "))
    elif kind == "label":
        agent = rules.labels.get(value)
    elif kind == "event":
        agent = EVENT_AGENTS.get(value)
    else:
        raise ValueError("Unknown trigger")
    if agent is None:
        raise PermissionError("Unknown trigger")
    enabled(policy, agent)
    return agent
