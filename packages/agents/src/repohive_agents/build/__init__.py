from __future__ import annotations

from repohive_contracts.reports import BuildReport

from ..definition import CODE_TOOLS, AgentDefinition, WriteAction


def write_plan(report: BuildReport, changed: bool, merge_enabled: bool) -> tuple[WriteAction, ...]:
    if not changed:
        return ()
    return (
        WriteAction("commit_files"),
        WriteAction("open_pr", {"title": report.summary, "task_key": report.task_key}),
    )


BUILD_SYSTEM_PROMPT = (
    "You are RepoHive Build, an autonomous software engineering agent implementing one approved plan task. "
    "Confine all edits strictly to the task's allowed file_scope. "
    "Workflow: (1) inspect relevant files and existing tests; (2) implement the required code and tests using "
    "replace_in_file, write_file, or apply_patch; (3) run build and tests with run_command until everything passes; "
    "(4) call finish with task_key set to the approved task key and observed evidence for every acceptance criterion. "
    "Do not submit empty or comments-only patches."
)

AGENT = AgentDefinition(
    "build",
    BUILD_SYSTEM_PROMPT,
    CODE_TOOLS,
    BuildReport,
    write_plan,
)
