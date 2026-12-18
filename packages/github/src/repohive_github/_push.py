from __future__ import annotations

import asyncio
import base64
import os
import signal
import tempfile


async def push_rebased_commit(
    full_name: str, token: str, staging: str, target: str, commit: str, expected_head: str
) -> None:
    """Move an existing PR ref only if it still points at the inspected commit.

    The only fetched ref is one the gate just created from validated Git Data objects.
    No sandbox-supplied Git config, working tree or hooks enter the writer.
    """
    remote = f"https://github.com/{full_name}.git"
    header = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env = {
        "PATH": os.defpath,
        "HOME": "/nonexistent",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "https",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
        "GIT_CONFIG_VALUE_0": "Authorization: Basic " + header,
    }
    with tempfile.TemporaryDirectory() as tmp:

        async def git(*args: str) -> None:
            proc = await asyncio.create_subprocess_exec(
                "git",
                "-c",
                "credential.helper=",
                "-c",
                "http.followRedirects=false",
                "-c",
                "core.hooksPath=/dev/null",
                *args,
                env=env,
                cwd=tmp,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            try:
                async with asyncio.timeout(120):
                    if await proc.wait():
                        raise RuntimeError("GitHub rejected the rebased ref update")
            finally:
                if proc.returncode is None:
                    os.killpg(proc.pid, signal.SIGKILL)
                    await proc.wait()

        await git("init", "--bare", "--template=")
        await git("fetch", "--no-tags", "--depth=1", remote, f"refs/heads/{staging}")
        ref = f"refs/heads/{target}"
        await git("push", f"--force-with-lease={ref}:{expected_head}", remote, f"{commit}:{ref}")
