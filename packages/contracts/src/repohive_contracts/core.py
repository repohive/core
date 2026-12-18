from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict

type AgentName = Literal["triage", "fix", "review", "rebase", "bump_deps", "plan", "build"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True, revalidate_instances="always")


class Mode(StrEnum):
    CLOUD = "CLOUD"
    SELF_HOSTED = "SELF_HOSTED"


class Plan(StrEnum):
    FREE = "FREE"
    PRO = "PRO"
    TEAM = "TEAM"
    ENTERPRISE = "ENTERPRISE"


class RunStatus(StrEnum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    VERIFYING = "VERIFYING"
    WRITING = "WRITING"
    DONE = "DONE"
    FAILED = "FAILED"
    CANCELED = "CANCELED"
