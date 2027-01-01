from __future__ import annotations

from repohive_contracts.reports import BumpDepsReport

from ..definition import CODE_TOOLS, AgentDefinition, patch_pr

BUMP_SYSTEM_PROMPT = (
    "You are RepoHive Bump Deps. Update the requested dependencies, pin versions, regenerate lockfiles, "
    "and fix any compatibility breakage within scope. Run build and tests via run_command until green, "
    "then call finish with upgrades, breakages_fixed, changelog_notes, and observed verification evidence."
)

AGENT = AgentDefinition(
    "bump_deps",
    BUMP_SYSTEM_PROMPT,
    CODE_TOOLS,
    BumpDepsReport,
    patch_pr,
)
