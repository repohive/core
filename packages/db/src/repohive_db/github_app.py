from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, SecretStr, model_validator

from .models import WorkspaceSettings
from .secrets import decrypt_secret
from .session import Database


class GitHubAppSettings(BaseModel):
    github_app_id: str = ""
    github_app_slug: str = "repohive"
    github_app_private_key: SecretStr = SecretStr("")
    github_app_private_key_path: str = ""
    github_webhook_secret: SecretStr = SecretStr("")
    repohive_secret_key: SecretStr = SecretStr(
        "dev-insecure-repohive-secret-key-change-in-production"
    )

    @model_validator(mode="after")
    def load_private_key(self) -> Self:
        key = self.github_app_private_key.get_secret_value()
        if not key and self.github_app_private_key_path:
            key = Path(self.github_app_private_key_path).read_text()
        self.github_app_private_key = SecretStr(key.replace("\\n", "\n"))
        return self


@dataclass(frozen=True)
class GitHubAppCredentials:
    app_id: str
    app_slug: str | None
    private_key: str = field(repr=False)
    webhook_secret: str = field(repr=False)
    source: Literal["workspace", "server"]

    @property
    def configured(self) -> bool:
        return bool(self.app_id and self.private_key)


def github_app_credentials(
    settings: GitHubAppSettings, workspace: WorkspaceSettings | None = None
) -> GitHubAppCredentials:
    if workspace and workspace.github_app_id and workspace.github_private_key_enc:
        key = settings.repohive_secret_key.get_secret_value()
        tid = workspace.tenant_id
        pem = decrypt_secret(key, tid, "github_private_key", workspace.github_private_key_enc)
        if pem:
            secret = decrypt_secret(
                key, tid, "github_webhook_secret", workspace.github_webhook_secret_enc
            )
            return GitHubAppCredentials(
                workspace.github_app_id,
                workspace.github_app_slug,
                pem.replace("\\n", "\n"),
                secret or "",
                "workspace",
            )
    return GitHubAppCredentials(
        settings.github_app_id,
        settings.github_app_slug,
        settings.github_app_private_key.get_secret_value(),
        settings.github_webhook_secret.get_secret_value(),
        "server",
    )


async def signing_credentials(
    db: Database, settings: GitHubAppSettings, tenant_id: UUID
) -> tuple[str, str]:
    async with db.tenant_session(tenant_id) as s:
        credentials = github_app_credentials(settings, await s.get(WorkspaceSettings, tenant_id))
        return credentials.app_id, credentials.private_key
