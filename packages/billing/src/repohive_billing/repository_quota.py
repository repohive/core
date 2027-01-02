"""Authoritative enabled-repository quota. Discovery and pause do not spend a slot."""

from dataclasses import dataclass

from repohive_contracts.core import Plan
from repohive_db.models import Repository, Tenant
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .entitlements import PLAN_LIMITS
from .plans import PLANS


@dataclass(frozen=True)
class RepositoryQuota:
    plan: Plan
    max_repos: int | None
    active_repos: int


class RepositoryLimitReached(PermissionError):
    def __init__(self, quota: RepositoryQuota):
        super().__init__(
            "The workspace repository limit is reached. Deactivate a repository before activating another."
        )
        self.quota = quota


async def enabled_repository_count(s: AsyncSession) -> int:
    return (
        await s.scalar(
            select(func.count())
            .select_from(Repository)
            .where(Repository.tenant_id == s.info["tenant_id"], Repository.enabled.is_(True))
        )
        or 0
    )


async def repository_quota(
    s: AsyncSession, tenant: Tenant, *, is_self_hosted: bool
) -> RepositoryQuota:
    if tenant.id != s.info["tenant_id"]:
        raise ValueError("Repository quota is outside the active workspace")
    return RepositoryQuota(
        plan=tenant.plan,
        max_repos=None if is_self_hosted else PLAN_LIMITS[tenant.plan].max_repos,
        active_repos=await enabled_repository_count(s),
    )


async def _lock_repository_plan(s: AsyncSession, *, read_only: bool) -> Tenant | None:
    tid = s.info["tenant_id"]
    # Some producers have pinned metadata pending in the ORM. Do not take
    # a repo lock by autoflushing before the tenant lock.
    with s.no_autoflush:
        if s.get_bind().dialect.name == "sqlite":
            # SQLite ignores SELECT FOR UPDATE; acquire its writer before reading count.
            # Contention/rollback can fail closed, never invent a slot.
            await s.execute(
                update(Tenant)
                .where(Tenant.id == tid)
                .values(plan=Tenant.plan)
                .execution_options(synchronize_session=False)
            )
        return await s.scalar(
            select(Tenant)
            .where(Tenant.id == tid)
            # Updates never change tenant identity. KEY SHARE from child FKs
            # (including webhook delivery insertion) must not deadlock a
            # later same-transaction upgrade to the quota writer.
            .with_for_update(read=True if read_only else False, key_share=not read_only)
            .execution_options(populate_existing=True)
        )


async def lock_repository_mutation(s: AsyncSession) -> Tenant | None:
    """Serialize explicit slot changes with other selections and plan edits until commit."""
    return await _lock_repository_plan(s, read_only=False)


async def lock_repository_scheduling(s: AsyncSession) -> Tenant | None:
    """Fence new scheduling against changes to the workspace's plan and slots."""
    return await _lock_repository_plan(s, read_only=True)


async def enforce_repository_activation(
    s: AsyncSession, tenant: Tenant, repo: Repository, *, is_self_hosted: bool
) -> None:
    if repo.tenant_id != tenant.id or tenant.id != s.info["tenant_id"]:
        raise PermissionError("Repository is outside the active workspace")
    if tenant.suspended:
        raise PermissionError("Workspace suspended")
    if is_self_hosted:
        return
    if repo.is_private and not PLANS[tenant.plan].private_repositories:
        raise PermissionError("Private repositories are not available on this workspace plan")
    quota = await repository_quota(s, tenant, is_self_hosted=False)
    if quota.max_repos is not None and quota.active_repos + int(not repo.enabled) > quota.max_repos:
        raise RepositoryLimitReached(quota)


async def enforce_repository_scheduling(
    s: AsyncSession, tenant: Tenant, *, is_self_hosted: bool
) -> None:
    """Over-cap legacy workspaces cannot schedule more work until choosing a valid subset."""
    if is_self_hosted:
        return
    quota = await repository_quota(s, tenant, is_self_hosted=False)
    if quota.max_repos is not None and quota.active_repos > quota.max_repos:
        raise RepositoryLimitReached(quota)
