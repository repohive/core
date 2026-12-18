from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from repohive_contracts.config import RepoEnvironment, RepoPolicy


def commit_sha(value: str) -> str:
    if not re.fullmatch("[0-9a-f]{40}", value):
        raise ValueError("Expected a full immutable commit SHA")
    return value


class BaseReader(Protocol):
    @property
    def base_sha(self) -> str: ...
    async def read(self, path: str) -> str | None: ...
    async def skill_paths(self) -> list[str]: ...


@dataclass(frozen=True)
class BaseConfiguration:
    base_sha: str
    policy: RepoPolicy
    environment: RepoEnvironment
    skills: dict[str, str]


async def load_configuration(reader: BaseReader) -> BaseConfiguration:
    sha = commit_sha(reader.base_sha)
    policy = await reader.read(".agents/policy.json")
    environment = await reader.read(".agents/environment.json")
    skills = {}
    for path in await reader.skill_paths():
        if not re.fullmatch(r"\.agents/skills/([\w-]+\.md|[\w-]+/SKILL\.md)", path):
            raise ValueError("Invalid skill path")
        body = await reader.read(path)
        if body is None:
            raise ValueError("Skill missing at base commit")
        skills[path] = body
    return BaseConfiguration(
        sha,
        RepoPolicy.model_validate_json(policy) if policy is not None else RepoPolicy(),
        RepoEnvironment.model_validate_json(environment)
        if environment is not None
        else RepoEnvironment(),
        skills,
    )
