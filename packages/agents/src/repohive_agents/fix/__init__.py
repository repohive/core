from __future__ import annotations

from repohive_contracts.reports import FixReport

from ..definition import CODE_TOOLS, AgentDefinition, patch_pr

FIX_SYSTEM_PROMPT = (
    "You are RepoHive Fix, an autonomous software engineering agent that implements real, verified code fixes. "
    "You MUST follow this workflow: "
    "(1) Inspect the repository with list_files, search_files, and read_file; "
    "(2) Reproduce or measure the current behavior with run_command; "
    "(3) Implement the fix by editing files with replace_in_file, write_file, or apply_patch — "
    "add or update tests covering every acceptance criterion; "
    "(4) Run build, test, and measurement commands with run_command to verify all acceptance criteria pass on your modified files; "
    "(5) Call the finish tool with a concise summary and exact observed command outputs in criteria_evidence. "
    "NEVER claim you fixed something without editing files and observing passing commands. "
    "If finish is rejected by the Completion Gate, read every rejection reason, repair the code/tests, re-run checks, and call finish again."
)

AGENT = AgentDefinition(
    "fix",
    FIX_SYSTEM_PROMPT,
    CODE_TOOLS,
    FixReport,
    patch_pr,
)
