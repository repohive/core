from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx
from repohive_contracts import AgentName, RepoPolicy
from repohive_policy.gates import authorize_trigger, safe_path
from repohive_policy.loader import commit_sha

from .auth import InstallationTokens


@dataclass(frozen=True)
class RepoAccess:
    client: httpx.AsyncClient
    tokens: InstallationTokens
    installation_id: int
    repository_id: int
    full_name: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", self.full_name) or any(
            part in {".", ".."} for part in self.full_name.split("/")
        ):
            raise ValueError("Invalid repository name")

    @property
    def prefix(self) -> str:
        return "/repos/" + self.full_name

    async def headers(self, **permissions: str) -> dict[str, str]:
        token = await self.tokens.get(self.installation_id, self.repository_id, permissions)
        return {"Authorization": f"Bearer {token.value}", "Accept": "application/vnd.github+json"}

    async def get(self, suffix: str, *, params: dict | None = None, **permissions: str) -> Any:
        response = await self.client.get(
            self.prefix + suffix,
            params=params,
            headers=await self.headers(**(permissions or {"contents": "read"})),
        )
        response.raise_for_status()
        return response.json()

    async def post(self, suffix: str, *, json: Any = None, **permissions: str) -> Any:
        """POST to the repository API with an explicitly scoped installation token."""
        if not permissions:
            raise ValueError("Explicit permissions required for repository writes")
        response = await self.client.post(
            self.prefix + suffix,
            json=json,
            headers=await self.headers(**permissions),
        )
        response.raise_for_status()
        return response.json()

    async def pages(self, suffix: str, key: str | None = None, **permissions: str) -> list[dict]:
        result = []
        for page in range(1, 102):
            data = await self.get(suffix, params={"per_page": 100, "page": page}, **permissions)
            batch = data[key] if key else data
            result.extend(batch)
            if len(batch) < 100:
                return result
        raise ValueError("GitHub result exceeds inspection limit")

    async def permission(self, login: str) -> str:
        data = await self.get(f"/collaborators/{quote(login, safe='')}/permission", metadata="read")
        return data["permission"]

    async def can_push(self, login: str) -> bool:
        return await self.permission(login) in {"admin", "maintain", "write"}

    async def authorize_trigger(
        self,
        policy: RepoPolicy,
        *,
        kind: str,
        value: str,
        login: str,
        association: str,
        bot: bool,
        fork: bool,
    ) -> AgentName:
        return authorize_trigger(
            policy,
            kind=kind,
            value=value,
            login=login,
            association=association,
            bot=bot,
            fork=fork,
            live_permission=await self.permission(login),
        )


class GitHubBaseReader:
    def __init__(self, access: RepoAccess, base_sha: str) -> None:
        self.access = access
        self._sha = commit_sha(base_sha)
        self._entries: dict[str, dict] | None = None

    @classmethod
    async def resolve(cls, access: RepoAccess, pull_number: int | None = None) -> GitHubBaseReader:
        if pull_number is not None:
            pr = await access.get(f"/pulls/{pull_number}", pull_requests="read")
            if pr["base"]["repo"]["id"] != access.repository_id:
                raise PermissionError("Unexpected PR base repository")
            return cls(access, pr["base"]["sha"])
        repo = await access.get("", metadata="read")
        return await cls.at_branch(access, repo["default_branch"])

    @classmethod
    async def at_branch(cls, access: RepoAccess, branch: str) -> GitHubBaseReader:
        info = await access.get("/branches/" + quote(branch, safe=""))
        return cls(access, info["commit"]["sha"])

    @property
    def base_sha(self) -> str:
        return self._sha

    async def entries(self) -> dict[str, dict]:
        if self._entries is None:
            commit = await self.access.get(f"/git/commits/{self.base_sha}")
            tree = await self.access.get(
                "/git/trees/" + commit["tree"]["sha"], params={"recursive": 1}
            )
            if tree["truncated"]:
                raise ValueError("Incomplete base tree")
            self._entries = {entry["path"]: entry for entry in tree["tree"]}
        return self._entries

    async def read(self, path: str) -> str | None:
        entry = (await self.entries()).get(safe_path(path))
        if entry is None:
            return None
        if entry["mode"] not in {"100644", "100755"} or entry.get("size", 0) > 2_000_000:
            raise ValueError("Expected a regular text file under 2 MB")
        blob = await self.access.get("/git/blobs/" + entry["sha"])
        if blob["encoding"] != "base64":
            raise ValueError("Unexpected Git blob encoding")
        return base64.b64decode(blob["content"]).decode()

    async def skill_paths(self) -> list[str]:
        return sorted(
            path
            for path in await self.entries()
            if re.fullmatch(r"\.agents/skills/([\w-]+\.md|[\w-]+/SKILL\.md)", path)
        )
