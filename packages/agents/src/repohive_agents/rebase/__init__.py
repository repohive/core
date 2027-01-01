from __future__ import annotations

from repohive_contracts.reports import RebaseReport

from ..definition import CODE_TOOLS, AgentDefinition, WriteAction


def write_plan(report: RebaseReport, changed: bool, merge_enabled: bool) -> tuple[WriteAction, ...]:
    if not changed:
        return (WriteAction("handoff", {"agent": "review"}),)
    return (
        WriteAction("commit_files"),
        WriteAction("update_rebased_pr"),
        WriteAction("handoff", {"agent": "review"}),
    )


REBASE_SYSTEM_PROMPT = (
    "You are RepoHive Rebase. Rebase the supplied PR head onto the pinned base while preserving intent. "
    "Resolve conflicts carefully with replace_in_file/write_file, finish the git rebase cleanly, "
    "run repository verification via run_command, and call finish with conflict_resolutions and observed evidence."
)

AGENT = AgentDefinition(
    "rebase",
    REBASE_SYSTEM_PROMPT,
    CODE_TOOLS,
    RebaseReport,
    write_plan,
)
