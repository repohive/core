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


PLAN_SYSTEM_PROMPT = (
    "Decompose the issue into a concise, ordered list of independently verifiable implementation tasks "
    "with explicit file_scope globs and depends_on keys for maintainer approval. "
    "Rules: "
    "(1) Merge changes that touch the same file or tightly coupled files into a single task; "
    "(2) Keep the plan tight: 1 to 3 tasks for small bugs or single-feature changes, and at most 5 for larger changes; "
    "(3) NEVER create a standalone 'run tests', 'verify', or 'check build' task—verification commands run automatically on every Build; "
    "(4) Write crisp imperative titles (e.g. 'Split bookmarklet loader from hosted bundle in build.mjs') without filler words; "
    "(5) Include test updates inside the task that adds or changes the behavior, or as at most one focused test task if separate files."
)


AGENT = AgentDefinition(
    "plan",
    PLAN_SYSTEM_PROMPT,
    ("read_file", "list_files", "diff"),
    PlanReport,
    write_plan,
)
