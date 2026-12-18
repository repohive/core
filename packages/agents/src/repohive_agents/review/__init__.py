from __future__ import annotations

from repohive_contracts.reports import ReviewReport

from ..definition import AgentDefinition, WriteAction


def write_plan(report: ReviewReport, changed: bool, merge_enabled: bool) -> tuple[WriteAction, ...]:
    actions = [WriteAction("review")]
    if merge_enabled and report.verdict == "approve":
        actions.append(WriteAction("evaluate_merge"))
    return tuple(actions)


AGENT = AgentDefinition(
    "review",
    "Review the proposed changes against their base. Identify concrete correctness, isolation and regression risks. Attach each finding to a changed file and line.",
    ("read_file", "list_files", "diff"),
    ReviewReport,
    write_plan,
)
