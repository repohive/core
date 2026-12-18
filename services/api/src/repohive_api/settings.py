from uuid import UUID

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from repohive_contracts import Plan


class ApiSettings(BaseSettings):
    database_url: str = "sqlite+aiosqlite:///repohive.db"
    temporal_host: str | None = "localhost:7233"
    temporal_namespace: str = "default"
    temporal_task_queue: str = "repohive"
    github_app_id: str = ""
    github_app_slug: str = "repohive"
    github_private_key_pem: SecretStr = SecretStr("")
    github_webhook_secret: SecretStr = SecretStr("")
    github_oauth_client_id: str = ""
    github_oauth_client_secret: SecretStr = ""
    stripe_api_key: SecretStr = SecretStr("")
    stripe_webhook_secret: SecretStr = SecretStr("")
    stripe_prices: dict[Plan, str] = {}
    dashboard_url: str = "http://localhost:3000"
    api_public_url: str = "http://localhost:8000"
    self_hosted: bool = False
    repohive_env: str = "development"
    seed_demo_data: bool = False
    default_tenant_id: UUID = UUID(int=1)
    cors_origins: list[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]
    otlp_endpoint: str | None = None
    api_bearer_token: SecretStr | None = None
    dev_auth: bool = False
    repohive_secret_key: SecretStr = SecretStr(
        "dev-insecure-repohive-secret-key-change-in-production"
    )
    provider_wrapping_keys: dict[str, SecretStr] = {}
    provider_key_version: str = "1"
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
