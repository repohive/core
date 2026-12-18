from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings


class WorkerSettings(BaseSettings):
    database_url: str = "sqlite+aiosqlite:///repohive.db"
    temporal_host: str = "localhost:7233"
    temporal_namespace: str = "default"
    temporal_task_queue: str = "repohive"
    sandbox_driver: Literal["docker", "ecs", "e2b"] = "docker"
    sandbox_images: dict[str, str] = {"python:3.12-slim": "python:3.12-bookworm"}
    registry_proxies: dict[str, str] = {}
    ecs_cluster: str = ""
    ecs_subnets: list[str] = []
    ecs_security_group: str = ""
    github_app_id: str = ""
    github_private_key_pem: SecretStr = SecretStr("")
    litellm_models: list[str] = Field(default_factory=lambda: ["openai/gpt-4o-mini"], min_length=1)
    provider_wrapping_keys: dict[str, SecretStr] = {}
    provider_key_version: str = "1"
    self_hosted: bool = False
    otlp_endpoint: str | None = None
