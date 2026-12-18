from __future__ import annotations

from repohive_contracts.reports import BuildReport

from ..definition import AgentDefinition, WriteAction


def write_plan(report: BuildReport, changed: bool, merge_enabled: bool) -> tuple[WriteAction, ...]:
    if not changed:
        return ()
    return (
        WriteAction("commit_files"),
        WriteAction("open_pr", {"title": report.summary, "task_key": report.task_key}),
    )


AGENT = AgentDefinition(
    "build",
    "Implement only the approved plan task. Confine all edits to its supplied file scope and address review findings within that scope.",
    ("read_file", "list_files", "diff", "write_file", "run_command"),
    BuildReport,
    write_plan,
)
