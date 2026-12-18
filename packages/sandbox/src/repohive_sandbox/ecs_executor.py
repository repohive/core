"""Private per-task SSH transport for the Fargate executor. Requires a writable /work."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import asyncssh

from .process import subprocess_run
from .runner import PACK_LIMIT


class Server(asyncssh.SSHServer):
    def __init__(self, public_key: asyncssh.SSHKey) -> None:
        self.public_key = public_key

    def begin_auth(self, username: str) -> bool:
        return True

    def public_key_auth_supported(self) -> bool:
        return True

    def validate_public_key(self, username: str, key: asyncssh.SSHKey) -> bool:
        return username == "runner" and key == self.public_key


async def main() -> None:
    host_key = asyncssh.import_private_key(os.environ.pop("RUNNER_HOST_KEY"))
    client_key = asyncssh.import_public_key(os.environ.pop("RUNNER_CLIENT_KEY"))
    lifetime = int(os.environ.pop("RUNNER_SECONDS"))
    if os.getuid() == 0:
        raise RuntimeError("Task definition must run as an unprivileged user")

    async def execute(process: asyncssh.SSHServerProcess) -> None:
        if not process.command:
            process.exit(1)
            return
        payload = bytearray()
        while chunk := await process.stdin.read(65536):
            payload.extend(chunk)
            if len(payload) > PACK_LIMIT:
                process.exit(1)
                return
        result = await subprocess_run(
            ["sh", "-c", process.command],
            cwd=Path("/work"),
            data=bytes(payload),
            timeout=lifetime,
            env={"PATH": os.defpath},
        )
        process.stdout.write(result.stdout)
        process.stderr.write(result.stderr)
        process.exit(result.returncode)

    async with await asyncssh.create_server(
        lambda: Server(client_key),
        "",
        8022,
        server_host_keys=[host_key],
        encoding=None,
        process_factory=execute,
    ):
        await asyncio.sleep(lifetime)


if __name__ == "__main__":
    asyncio.run(main())
