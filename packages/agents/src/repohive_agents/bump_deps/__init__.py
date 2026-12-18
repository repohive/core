from __future__ import annotations

from repohive_contracts.reports import BumpDepsReport

from ..definition import AgentDefinition, patch_pr

AGENT = AgentDefinition(
    "bump_deps",
    "Update the requested dependencies, pin versions, regenerate their lockfiles, and fix compatibility breakage within scope.",
    ("read_file", "list_files", "diff", "write_file", "run_command"),
    BumpDepsReport,
    patch_pr,
)
