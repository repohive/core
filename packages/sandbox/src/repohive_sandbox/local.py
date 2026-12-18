from __future__ import annotations

import os
import tempfile
from pathlib import Path

from repohive_contracts.config import RepoEnvironment

from .process import Result, subprocess_run
from .runner import IsolatedRunner

SYSTEM_DIRS = ["/" + name for name in ("bin", "lib", "lib64", "sbin") if Path("/" + name).exists()]


class LocalTestSandboxDriver(IsolatedRunner):
    """Linux dev runner. Bubblewrap exposes system binaries and a fresh temp workspace only."""

    local_sources = True
    directory: tempfile.TemporaryDirectory | None = None

    async def _start(self, config: RepoEnvironment, seconds: int) -> None:
        if config.network_allowlist:
            raise PermissionError("Local test runner supports offline execution only")
        self.directory = tempfile.TemporaryDirectory(prefix="repohive-")
        if os.getuid() == 0:
            os.chown(self.directory.name, 65532, 65532)

    async def _command(self, command: str, data: bytes, timeout: float) -> Result:
        assert self.directory
        args = [
            "bwrap",
            "--die-with-parent",
            "--new-session",
            "--unshare-all",
            "--cap-drop",
            "ALL",
            "--ro-bind",
            "/usr",
            "/usr",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--bind",
            self.directory.name,
            "/work",
            "--chdir",
            "/work",
        ]
        if os.getuid() == 0:
            args.extend(["--uid", "65532", "--gid", "65532"])
        for directory in SYSTEM_DIRS:
            args.extend(["--ro-bind", directory, directory])
        return await subprocess_run(
            [
                *args,
                "--",
                "prlimit",
                "--fsize=134217728",
                "--as=2147483648",
                "--nproc=256",
                "--",
                *self.shell(command),
            ],
            timeout=timeout,
            data=data,
            env={"PATH": os.defpath},
        )

    async def _stop(self) -> None:
        if self.directory:
            self.directory.cleanup()
            self.directory = None
