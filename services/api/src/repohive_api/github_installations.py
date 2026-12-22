from uuid import UUID

import httpx
from repohive_contracts.webhooks import HookRepository
from repohive_db import GithubInstallation, Repository
from repohive_db.github_app import GitHubAppCredentials
from repohive_github import app_jwt
from sqlalchemy import case
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .runtime import scoped

GITHUB_API = "https://api.github.com"


def app_headers(app: GitHubAppCredentials) -> dict[str, str]:
    if not app.configured:
        raise ValueError("GitHub App credentials are missing")
    return {"Authorization": f"Bearer {app_jwt(app.app_id, app.private_key)}"}


async def user_has_installation(client: httpx.AsyncClient, token: str, github_id: int) -> bool:
    page = 1
    while True:
        response = await client.get(
            f"{GITHUB_API}/user/installations",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            params={"page": page, "per_page": 100},
        )
        response.raise_for_status()
        data = response.json()
        installations = data["installations"]
        if any(item["id"] == github_id for item in installations):
            return True
        if "next" not in response.links and (
            len(installations) < 100 or page * 100 == data.get("total_count")
        ):
            return False
        page += 1


def _insert(s: AsyncSession, model):
    return (pg_insert if s.get_bind().dialect.name == "postgresql" else sqlite_insert)(model)


async def link_installation(
    s: AsyncSession, github_id: int, account_login: str, permissions: dict
) -> GithubInstallation | None:
    # The global unique index sees other tenants even under FORCE RLS.
    await s.execute(
        _insert(s, GithubInstallation)
        .values(
            tenant_id=s.info["tenant_id"],
            github_id=github_id,
            account_login=account_login,
            permissions=permissions,
        )
        .on_conflict_do_nothing(index_elements=["github_id"])
    )
    row = await s.scalar(
        scoped(s, GithubInstallation)
        .where(GithubInstallation.github_id == github_id)
        .with_for_update()
    )
    if row is not None:
        row.account_login = account_login
        row.permissions = permissions
        row.suspended_at = None
    return row


async def sync_repositories(
    s: AsyncSession,
    client: httpx.AsyncClient,
    headers: dict[str, str],
    install: GithubInstallation,
) -> int:
    token = await client.post(
        f"{GITHUB_API}/app/installations/{install.github_id}/access_tokens",
        headers=headers,
        json={"permissions": {"metadata": "read"}},
    )
    token.raise_for_status()
    auth = {"Authorization": f"Bearer {token.json()['token']}"}
    page = 1
    count = 0
    while True:
        resp = await client.get(
            f"{GITHUB_API}/installation/repositories",
            headers=auth,
            params={"page": page, "per_page": 100},
        )
        resp.raise_for_status()
        data = resp.json()
        repos = [HookRepository.model_validate(item) for item in data["repositories"]]
        if repos:
            await upsert_repositories(s, install.id, repos)
        count += len(repos)
        if "next" not in resp.links and (len(repos) < 100 or count == data.get("total_count")):
            return count
        page += 1


async def upsert_repositories(
    s: AsyncSession, install_id: UUID, repos: list[HookRepository]
) -> None:
    stmt = _insert(s, Repository).values(
        [
            dict(
                tenant_id=s.info["tenant_id"],
                installation_id=install_id,
                github_id=repo.id,
                full_name=repo.full_name,
                default_branch=repo.default_branch,
                is_private=repo.private,
                enabled=False,
            )
            for repo in repos
        ]
    )
    await s.execute(
        stmt.on_conflict_do_update(
            index_elements=["tenant_id", "github_id"],
            set_={
                **{
                    col: stmt.excluded[col]
                    for col in ("installation_id", "full_name", "default_branch", "is_private")
                },
                # A new installation is a different authorization to automate;
                # a re-sync of the same grant never changes the chosen slot.
                "enabled": case(
                    (Repository.installation_id == stmt.excluded.installation_id, Repository.enabled),
                    else_=False,
                ),
            },
        )
    )
