from __future__ import annotations

from repohive_contracts.reports import RebaseReport

from ..definition import AgentDefinition, WriteAction


def write_plan(report: RebaseReport, changed: bool, merge_enabled: bool) -> tuple[WriteAction, ...]:
    if not changed:
        return (WriteAction("handoff", {"agent": "review"}),)
    return (
        WriteAction("commit_files"),
        WriteAction("update_rebased_pr"),
        WriteAction("handoff", {"agent": "review"}),
    )


AGENT = AgentDefinition(
    "rebase",
    "Rebase the supplied PR head onto the pinned base. Preserve intent. Resolve only conflicts you understand and finish the rebase before reporting.",
    ("read_file", "list_files", "diff", "write_file", "run_command"),
    RebaseReport,
    write_plan,
)
