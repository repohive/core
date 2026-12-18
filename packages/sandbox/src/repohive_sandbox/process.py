from __future__ import annotations

import asyncio
import os
import signal
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Result:
    returncode: int
    stdout: bytes
    stderr: bytes

    def check(self) -> Result:
        if self.returncode:
            raise RuntimeError(
                f"Command exited with {self.returncode}: {self.stderr[:1000].decode(errors='replace')}"
            )
        return self


async def subprocess_run(
    args: list[str],
    *,
    timeout: float,
    data: bytes = b"",
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    limit: int = 4_000_000,
) -> Result:
    proc = await asyncio.create_subprocess_exec(
        *args,
        env=env,
        cwd=cwd,
        start_new_session=True,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def read(stream: asyncio.StreamReader) -> bytes:
        buffer = bytearray()
        while chunk := await stream.read(65536):
            buffer.extend(chunk)
            if len(buffer) > limit:
                raise ValueError("Sandbox output limit exceeded")
        return bytes(buffer)

    async def send() -> None:
        assert proc.stdin
        try:
            proc.stdin.write(data)
            await proc.stdin.drain()
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            proc.stdin.close()

    assert proc.stdout and proc.stderr
    try:
        async with asyncio.timeout(timeout):
            async with asyncio.TaskGroup() as group:
                stdout = group.create_task(read(proc.stdout))
                stderr = group.create_task(read(proc.stderr))
                group.create_task(send())
            return Result(await proc.wait(), stdout.result(), stderr.result())
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        # Drain canceled pipe readers so a full pipe cannot stall subprocess cleanup.
        await proc.communicate()
