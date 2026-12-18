from __future__ import annotations

from repohive_contracts.reports import FixReport

from ..definition import AgentDefinition, patch_pr

AGENT = AgentDefinition(
    "fix",
    "Reproduce the reported behavior, identify its cause, and implement a scoped fix. Keep unrelated changes out of the patch.",
    ("read_file", "list_files", "diff", "write_file", "run_command"),
    FixReport,
    patch_pr,
)
