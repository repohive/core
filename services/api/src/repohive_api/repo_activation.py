"""Scoped RepoHive API adapters for the authoritative billing quota."""
from uuid import UUID

from fastapi import HTTPException, Request
from repohive_billing.repository_quota import (
    RepositoryLimitReached,
    enforce_repository_activation,
    lock_repository_mutation,
)
from repohive_db import GithubInstallation, Repository, Tenant, TenantMembership

from .runtime import Session, scoped


def limit_rejection(exc: RepositoryLimitReached) -> HTTPException:
    return HTTPException(
        409,
        {
            "code": "repo_limit_reached",
            "message": str(exc),
            "plan": exc.quota.plan.value,
            "max_repos": exc.quota.max_repos,
            "active_repos": exc.quota.active_repos,
        },
    )


async def require_repo_manager(request: Request, s: Session, *, final: bool = False) -> None:
    user_id = request.state.user_id
    if user_id is None:
        # Existing server bearer/development authentication is scoped to the
        # trusted default workspace; it does not represent a viewer account.
        return
    await require_repo_manager_user(s, user_id, final=final)


async def require_repo_manager_user(s: Session, user_id: UUID, *, final: bool = False) -> None:
    stmt = (
        scoped(s, TenantMembership)
        .where(TenantMembership.user_id == user_id)
        .with_only_columns(TenantMembership.role)
    )
    role = await s.scalar(stmt.with_for_update(read=True) if final else stmt)
    if role not in {"owner", "admin"}:
        raise HTTPException(403, {
            "code": "repo_manage_required", "message": "Repository management requires a workspace owner or admin"
        })


async def locked_workspace(s: Session) -> Tenant:
    tenant = await lock_repository_mutation(s)
    if tenant is None:
        raise HTTPException(404, "Workspace not found")
    return tenant


async def locked_repository(s: Session, repo_id: UUID) -> Repository:
    repo = await s.scalar(
        scoped(s, Repository).where(Repository.id == repo_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    if repo is None:
        raise HTTPException(404, "Repository not found")
    return repo


async def locked_installation(s: Session, installation_id: UUID) -> GithubInstallation:
    row = await s.scalar(
        scoped(s, GithubInstallation)
        .where(GithubInstallation.id == installation_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise HTTPException(404, "GithubInstallation not found")
    return row


async def locked_repository_grant(
    s: Session, repo_id: UUID
) -> tuple[Repository, GithubInstallation]:
    """Caller owns the tenant writer. Resolve fresh grant in installation-before-repo order."""
    installation_id = await s.scalar(
        scoped(s, Repository).where(Repository.id == repo_id).with_only_columns(Repository.installation_id)
    )
    if installation_id is None:
        raise HTTPException(404, "Repository not found")
    installation = await locked_installation(s, installation_id)
    repo = await locked_repository(s, repo_id)
    if repo.installation_id != installation.id:
        raise HTTPException(409, {
            "code": "repo_installation_unavailable", "message": "The linked installation changed."
        })
    return repo, installation


async def check_activation(
    request: Request, s: Session, tenant: Tenant, repo: Repository, installation: GithubInstallation
) -> None:
    if installation.tenant_id != repo.tenant_id or installation.suspended_at is not None:
        raise HTTPException(409, {
            "code": "repo_installation_unavailable", "message": "The linked installation is unavailable."
        })
    if tenant.suspended:
        raise HTTPException(403, "Workspace suspended")
    try:
        await enforce_repository_activation(
            s, tenant, repo, is_self_hosted=request.app.state.settings.self_hosted
        )
    except RepositoryLimitReached as exc:
        raise limit_rejection(exc) from exc
    except PermissionError as exc:
        raise HTTPException(403, {
            "code": "private_repository_plan_required", "message": str(exc)
        }) from exc
