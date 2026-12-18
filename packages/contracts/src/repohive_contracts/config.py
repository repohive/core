from __future__ import annotations

from typing import Literal

from pydantic import ConfigDict, Field, PositiveInt
from pydantic.alias_generators import to_camel

from .core import AgentName, Contract


class ConfigContract(Contract):
    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, serialize_by_alias=True
    )


class Verification(ConfigContract):
    setup: str | None = None
    commands: list[str] = Field(default_factory=list)
    timeout_sec: PositiveInt = 900


class Triggers(ConfigContract):
    commands: dict[str, AgentName] = Field(default_factory=dict)
    labels: dict[str, AgentName] = Field(default_factory=dict)
    allowed_actors: list[str] = Field(default_factory=list)
    author_associations: list[str] = Field(
        default_factory=lambda: ["OWNER", "MEMBER", "COLLABORATOR"]
    )


class AutoMergeRules(ConfigContract):
    authors: Literal["maintainers", "planned", "maintainers_or_planned"] = "maintainers"
    paths: list[str] = Field(min_length=1)
    require_checks: list[str] = Field(default_factory=list)


class AgentPolicy(ConfigContract):
    require_write_approval: bool = False
    enabled: bool = False
    allow: list[str] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=list)
    auto_merge: AutoMergeRules | Literal[False] = False
    max_files_changed: PositiveInt | None = None
    max_diff_lines: PositiveInt | None = None
    model: str | None = None


class RepoPolicy(ConfigContract):
    version: Literal[1] = 1
    verify: Verification = Field(default_factory=Verification)
    triggers: Triggers = Field(default_factory=Triggers)
    agents: dict[AgentName, AgentPolicy] = Field(default_factory=dict)
    max_files_changed: PositiveInt = 15
    max_diff_lines: PositiveInt = 1000
    model_overrides: dict[AgentName, str] = Field(default_factory=dict)
    mention_policy: Literal["neutralize", "strip"] = "neutralize"


class RepoEnvironment(ConfigContract):
    base_image: str = "python:3.12-slim"
    setup_commands: list[str] = Field(default_factory=list)
    env_allowlist: list[str] = Field(default_factory=list)
    network_allowlist: list[str] = Field(default_factory=list)
    timeout_seconds: PositiveInt = 900
