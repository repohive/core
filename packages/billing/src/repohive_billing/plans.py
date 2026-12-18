from __future__ import annotations

import os
from dataclasses import dataclass

from repohive_contracts.core import AgentName, Plan

ALL_AGENTS: frozenset[AgentName] = frozenset(
    {"triage", "fix", "review", "rebase", "bump_deps", "plan", "build"}
)


@dataclass(frozen=True)
class Entitlements:
    concurrency: int
    sandbox_minutes: int
    managed_tokens: int
    byok: bool
    private_repositories: bool
    agents: frozenset[AgentName]


PLANS = {
    Plan.FREE: Entitlements(1, 60, 100_000, False, False, frozenset({"triage", "fix", "review"})),
    Plan.PRO: Entitlements(3, 600, 1_000_000, True, True, ALL_AGENTS - {"plan", "build"}),
    Plan.TEAM: Entitlements(10, 3000, 5_000_000, True, True, ALL_AGENTS),
    Plan.ENTERPRISE: Entitlements(50, 20_000, 50_000_000, True, True, ALL_AGENTS),
}


def self_hosted() -> bool:
    return os.getenv("SELF_HOSTED", "false").casefold() == "true"


def check_entitlements(
    plan: Plan,
    agent: AgentName,
    *,
    private: bool,
    byok: bool,
    active: int,
    sandbox_seconds: int,
    managed_tokens: int,
    requested_tokens: int = 1,
    requested_seconds: int = 1,
    is_self_hosted: bool | None = None,
) -> None:
    if min(active, sandbox_seconds, managed_tokens, requested_tokens, requested_seconds) < 0:
        raise ValueError("Usage and reservations must be nonnegative")
    if (self_hosted() if is_self_hosted is None else is_self_hosted):
        return
    limits = PLANS[plan]
    if (
        agent not in limits.agents
        or (private and not limits.private_repositories)
        or (byok and not limits.byok)
    ):
        raise PermissionError("Feature outside tenant plan")
    if active >= limits.concurrency:
        raise PermissionError("Tenant concurrency limit reached")
    if sandbox_seconds + requested_seconds > limits.sandbox_minutes * 60:
        raise PermissionError("Monthly sandbox allowance exhausted")
    if not byok and managed_tokens + requested_tokens > limits.managed_tokens:
        raise PermissionError("Monthly managed token quota exhausted")
