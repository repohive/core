import json
from typing import Annotated
from uuid import UUID

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from repohive_contracts import Plan
from repohive_db.github_app import GitHubAppSettings


class ApiSettings(BaseSettings, GitHubAppSettings):
    database_url: str = "sqlite+aiosqlite:///repohive.db"
    temporal_host: str | None = "localhost:7233"
    temporal_namespace: str = "default"
    temporal_task_queue: str = "repohive"
    github_app_client_id: str = ""
    github_app_client_secret: SecretStr = SecretStr("")
    github_oauth_client_id: str = ""
    github_oauth_client_secret: SecretStr = SecretStr("")
    stripe_api_key: SecretStr = SecretStr("")
    stripe_webhook_secret: SecretStr = SecretStr("")
    stripe_prices: dict[Plan, str] = {}
    dashboard_url: str = "http://localhost:3000"
    auth_cookie_domain: str | None = None
    api_public_url: str = "http://localhost:8000"
    self_hosted: bool = False
    repohive_env: str = "development"
    enable_dev_endpoints: bool = Field(
        default=False, validation_alias="REPOHIVE_ENABLE_DEV_ENDPOINTS"
    )
    rate_limit_enabled: bool = Field(
        default=True, validation_alias="REPOHIVE_RATE_LIMIT_ENABLED"
    )
    rate_limit_auth_per_minute: int = 30
    rate_limit_contact_per_minute: int = 10
    seed_demo_data: bool = False
    default_tenant_id: UUID = UUID(int=1)
    cors_origins: list[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]
    otlp_endpoint: str | None = None
    api_bearer_token: SecretStr | None = None
    admin_logins: Annotated[list[str], NoDecode] = Field(
        default_factory=list, validation_alias="REPOHIVE_ADMIN_LOGINS"
    )
    admin_emails: Annotated[list[str], NoDecode] = Field(
        default_factory=list, validation_alias="REPOHIVE_ADMIN_EMAILS"
    )
    dev_auth: bool = False
    provider_wrapping_keys: dict[str, SecretStr] = {}
    provider_key_version: str = "1"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_from: str = "no-reply@repohive.stashdev.com"
    smtp_use_tls: bool = True
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    def __init__(self, **values):
        # Support the Python field names without accepting unprefixed environment variables.
        for name in ("admin_emails", "admin_logins", "enable_dev_endpoints", "rate_limit_enabled"):
            if name in values:
                values[f"REPOHIVE_{name.upper()}"] = values.pop(name)
        super().__init__(**values)

    @field_validator("admin_logins", "admin_emails", mode="before")
    @classmethod
    def normalize_allowlist(cls, value):
        if isinstance(value, str):
            value = json.loads(value) if value.lstrip().startswith("[") else value.split(",")
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError("Expected a list of strings")
        return [item.strip().lower() for item in value if item.strip()]
