from __future__ import annotations

from repohive_contracts.reports import PlanReport

from ..definition import AgentDefinition, WriteAction


def write_plan(report: PlanReport, changed: bool, merge_enabled: bool) -> tuple[WriteAction, ...]:
    return (
        WriteAction(
            "save_plan",
            {"status": "pending_approval", "tasks": [t.model_dump() for t in report.tasks]},
        ),
    )


AGENT = AgentDefinition(
    "plan",
    "Decompose the issue into ordered, independently verifiable tasks with explicit file scope and dependencies. Return a task graph for maintainer approval.",
    ("read_file", "list_files", "diff"),
    PlanReport,
    write_plan,
)
