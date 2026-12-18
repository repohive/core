from __future__ import annotations

import asyncio
import base64
import os
import re
import shlex
import tempfile
from abc import ABC, abstractmethod
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from repohive_contracts.checkout import CloneGrant
from repohive_contracts.config import RepoEnvironment

from .process import Result, subprocess_run

PACK_LIMIT = 64 * 1024 * 1024


class SandboxRunner(Protocol):
    async def start(self, environment: RepoEnvironment) -> None: ...
    async def clone_repo(
        self,
        source: str,
        sha: str,
        grant: CloneGrant | None = None,
        *,
        extra_sha: str | None = None,
    ) -> None: ...
    async def exec(self, command: str, *, timeout: float | None = None) -> Result: ...
    async def read_file(self, path: str) -> str: ...
    async def write_file(self, path: str, content: str) -> None: ...
    async def diff(self) -> str: ...
    async def stop(self) -> None: ...


class ZeroCredentialGuard:
    # Only operator-supplied non-secret build settings may cross the boundary.
    public_keys = frozenset({"LANG", "LC_ALL", "TZ", "CI", "NODE_ENV", "PYTHONUTF8", "NO_COLOR"})

    def __init__(
        self,
        *,
        public_env: dict[str, str] | None = None,
        registry_hosts: frozenset[str] = frozenset(),
        max_seconds: int = 1800,
    ) -> None:
        self.public_env = dict(public_env or {})
        for host in registry_hosts:
            if not re.fullmatch(
                r"(?![0-9.]+$)(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]*[a-z0-9])?",
                host,
            ):
                raise ValueError("Registry proxies require exact DNS names")
        self.registry_hosts = registry_hosts
        self.max_seconds = max_seconds

    def environment(self, config: RepoEnvironment) -> dict[str, str]:
        if set(config.network_allowlist) - self.registry_hosts:
            raise PermissionError("Network request outside operator registry allowlist")
        return {
            k: v
            for k, v in self.public_env.items()
            if k in self.public_keys and k in config.env_allowlist
        }

    @staticmethod
    def git_env(source: str, grant: CloneGrant | None, local: bool) -> dict[str, str]:
        env = {
            "PATH": os.defpath,
            "HOME": "/nonexistent",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": "https",
            "GIT_CONFIG_COUNT": "0",
        }
        if local and Path(source).is_absolute() and grant is None:
            env["GIT_ALLOW_PROTOCOL"] = "file"
            return env
        match = re.fullmatch(r"https://github\.com/([\w-]+/[\w.-]+?)\.git", source)
        if not match:
            raise ValueError("Expected canonical GitHub HTTPS clone URL")
        if grant:
            remaining = grant.expires_at - datetime.now(UTC)
            if grant.repository != match[1] or not timedelta(0) < remaining <= timedelta(minutes=5):
                raise PermissionError("Invalid read-only clone lease")
            auth = base64.b64encode(
                ("x-access-token:" + grant.token.get_secret_value()).encode()
            ).decode()
            env.update(
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="http.https://github.com/.extraHeader",
                GIT_CONFIG_VALUE_0="Authorization: Basic " + auth,
            )
        return env


def relative_file(path: str) -> str:
    if (
        any(part in {"", ".", "..", ".git"} for part in path.split("/"))
        or "\\" in path
        or not all(c.isprintable() for c in path)
    ):
        raise ValueError("Expected relative working tree path")
    return shlex.quote(path)


class IsolatedRunner(ABC):
    local_sources = False
    workdir = "/work"

    def __init__(self, guard: ZeroCredentialGuard | None = None) -> None:
        self.guard = guard or ZeroCredentialGuard()
        self.env: dict[str, str] = {}
        self.deadline = 0.0
        self.base = ""
        self.active = False

    async def start(self, environment: RepoEnvironment) -> None:
        if self.active:
            raise RuntimeError("Runner already active")
        self.env = self.guard.environment(environment)
        seconds = min(environment.timeout_seconds, self.guard.max_seconds)
        self.deadline = asyncio.get_running_loop().time() + seconds
        self.active = True
        try:
            async with asyncio.timeout(seconds):
                await self._start(environment, seconds)
        except BaseException:
            await self.stop()
            raise

    def remaining(self, timeout: float | None = None) -> float:
        seconds = self.deadline - asyncio.get_running_loop().time()
        if not self.active or seconds <= 0:
            raise TimeoutError("Sandbox wall-clock limit reached")
        return min(seconds, timeout) if timeout is not None else seconds

    async def clone_repo(
        self,
        source: str,
        sha: str,
        grant: CloneGrant | None = None,
        *,
        extra_sha: str | None = None,
    ) -> None:
        commits = [sha] + ([extra_sha] if extra_sha else [])
        if self.base or any(not re.fullmatch("[a-f0-9]{40}", c) for c in commits):
            raise ValueError("A fresh checkout requires immutable SHAs")
        # Fetch in a trusted empty bare repository. Only Git objects enter the executor.
        env = self.guard.git_env(source, grant, self.local_sources)
        with tempfile.TemporaryDirectory() as tmp:

            async def git(*args: str, data: bytes = b"") -> Result:
                deadline = self.remaining()
                if grant:
                    deadline = min(deadline, (grant.expires_at - datetime.now(UTC)).total_seconds())
                result = await subprocess_run(
                    ["git", "-c", "credential.helper=", "-c", "http.followRedirects=false", *args],
                    cwd=Path(tmp),
                    env=env,
                    data=data,
                    timeout=deadline,
                    limit=PACK_LIMIT,
                )
                if result.returncode:
                    raise RuntimeError("Read-only checkout failed")
                return result

            await git("init", "--bare", "--template=")
            await git("fetch", "--no-tags", "--no-recurse-submodules", source, *commits)
            objects = await git(
                "pack-objects", "--stdout", "--revs", data=("\n".join(commits) + "\n").encode()
            )
        # No remote, credential helper, host config or clone environment is transferred.
        cmd = (
            f"git init -q --template= && git index-pack --stdin >/dev/null && "
            f"git -c core.hooksPath=/dev/null checkout -q --detach {extra_sha or sha}"
        )
        (await self._command(cmd, objects.stdout, self.remaining())).check()
        self.base = sha

    @abstractmethod
    async def _start(self, config: RepoEnvironment, seconds: int) -> None: ...
    @abstractmethod
    async def _command(self, command: str, data: bytes, timeout: float) -> Result: ...
    @abstractmethod
    async def _stop(self) -> None: ...

    async def stop(self) -> None:
        try:
            await self._stop()
        finally:
            self.active, self.base = False, ""

    def shell(self, command: str) -> list[str]:
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": "/tmp",
            "GIT_AUTHOR_NAME": "RepoHive",
            "GIT_COMMITTER_NAME": "RepoHive",
            "GIT_AUTHOR_EMAIL": "runner@localhost",
            "GIT_COMMITTER_EMAIL": "runner@localhost",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            **self.env,
        }
        return ["env", "-i", *(f"{k}={v}" for k, v in env.items()), "sh", "-c", command]

    async def _ready_command(
        self, cmd: str, data: bytes = b"", timeout: float | None = None
    ) -> Result:
        if not self.base:
            raise RuntimeError("Complete credential-free checkout before agent execution")
        try:
            seconds = self.remaining(timeout)
            async with asyncio.timeout(seconds):
                return await self._command(cmd, data, seconds)
        except (TimeoutError, asyncio.CancelledError):
            await self.stop()
            raise

    async def exec(self, command: str, *, timeout: float | None = None) -> Result:
        return await self._ready_command(command, timeout=timeout)

    def _check_file(self, path: str) -> str:
        q = relative_file(path)
        return f'p=$(realpath -m -- {q}) && [ "$p" = "$(pwd)/"{q} ] && '

    async def read_file(self, path: str) -> str:
        res = await self._ready_command(self._check_file(path) + "cat -- " + relative_file(path))
        return res.check().stdout.decode()

    async def write_file(self, path: str, content: str) -> None:
        q = relative_file(path)
        cmd = self._check_file(path) + f'mkdir -p -- "$(dirname -- {q})" && cat > {q}'
        (await self._ready_command(cmd, content.encode())).check()

    async def diff(self) -> str:
        res = await self.exec(
            f"ancestor=$(git merge-base {self.base} HEAD) && git add -A && "
            'git diff --cached --no-ext-diff --no-textconv --binary "$ancestor" --'
        )
        return res.check().stdout.decode()
