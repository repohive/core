from __future__ import annotations

import shlex

from e2b import AsyncSandbox, CommandExitException
from repohive_contracts.config import RepoEnvironment

from .process import Result
from .runner import IsolatedRunner, ZeroCredentialGuard


class E2BSandboxDriver(IsolatedRunner):
    workdir = "/home/user/repohive-checkout"

    def __init__(
        self,
        templates: dict[str, str],
        *,
        api_key: str | None = None,
        guard: ZeroCredentialGuard | None = None,
    ) -> None:
        super().__init__(guard)
        self.templates, self.api_key = templates, api_key
        self.sandbox: AsyncSandbox | None = None

    async def _start(self, config: RepoEnvironment, seconds: int) -> None:
        self.sandbox = await AsyncSandbox.create(
            self.templates[config.base_image],
            timeout=seconds,
            secure=True,
            api_key=self.api_key,
            network={
                "deny_out": ["0.0.0.0/0"],
                "allow_out": config.network_allowlist,
                "allow_public_traffic": False,
            },
        )

        await self.sandbox.commands.run(
            "mkdir -m 700 -- " + self.workdir, user="user", timeout=self.remaining()
        )

    async def _command(self, command: str, data: bytes, timeout: float) -> Result:
        assert self.sandbox
        stdout, stderr = bytearray(), bytearray()

        def collect(buffer: bytearray, text: str) -> None:
            buffer.extend(text.encode())
            if len(buffer) > 4_000_000:
                raise ValueError("Sandbox output limit exceeded")

        proc = await self.sandbox.commands.run(
            shlex.join(self.shell(command)),
            user="user",
            cwd=self.workdir,
            background=True,
            stdin=bool(data),
            retain_output=False,
            on_stdout=lambda text: collect(stdout, text),
            on_stderr=lambda text: collect(stderr, text),
            timeout=timeout,
        )
        try:
            if data:
                for i in range(0, len(data), 65536):
                    await proc.send_stdin(data[i : i + 65536])
                await proc.close_stdin()
            result = await proc.wait()
        except CommandExitException as exc:
            return Result(exc.exit_code, bytes(stdout), bytes(stderr))
        return Result(result.exit_code, bytes(stdout), bytes(stderr))

    async def _stop(self) -> None:
        if self.sandbox:
            await self.sandbox.kill()
            self.sandbox = None
