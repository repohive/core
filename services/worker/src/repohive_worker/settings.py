from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from repohive_db.github_app import GitHubAppSettings


class WorkerSettings(BaseSettings, GitHubAppSettings):
    database_url: str = "sqlite+aiosqlite:///repohive.db"
    temporal_host: str = "localhost:7233"
    temporal_namespace: str = "default"
    temporal_task_queue: str = "repohive"
    sandbox_driver: Literal["docker", "ecs", "e2b"] = "docker"
    sandbox_images: dict[str, str] = {
        "python:3.12-slim": "repohive/sandbox:latest",
        "node:22-slim": "repohive/sandbox:latest",
        "ubuntu:24.04": "repohive/sandbox:latest",
    }
    registry_proxies: dict[str, str] = {}
    ecs_cluster: str = ""
    ecs_subnets: list[str] = []
    ecs_security_group: str = ""
    provider_wrapping_keys: dict[str, SecretStr] = {}
    provider_key_version: str = "1"
    self_hosted: bool = False
    dashboard_url: str = "https://platform.repohive.stashdev.com"
    default_run_token_budget: int = 200_000
    otlp_endpoint: str | None = None
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
