from __future__ import annotations

import asyncio
import io
import shlex
import tarfile
from contextlib import AsyncExitStack
from uuid import uuid4

from aiodocker import Docker, DockerError
from aiodocker.containers import DockerContainer
from repohive_contracts.config import RepoEnvironment

from .process import Result
from .runner import IsolatedRunner, ZeroCredentialGuard


class DockerSandboxDriver(IsolatedRunner):
    """Use a fresh internal bridge with only the requested registry reverse proxies attached."""

    def __init__(
        self,
        *,
        images: dict[str, str],
        registry_proxies: dict[str, str] | None = None,
        guard: ZeroCredentialGuard | None = None,
    ) -> None:
        self.proxies = dict(registry_proxies or {})
        super().__init__(guard or ZeroCredentialGuard(registry_hosts=frozenset(self.proxies)))
        self.images = dict(images)
        self.resources = AsyncExitStack()
        self.container: DockerContainer | None = None

    async def start(self, environment: RepoEnvironment) -> None:
        # Hosts the operator has not provisioned a registry proxy for simply get no network
        # (the sandbox runs with NetworkMode "none"); never grant more than the operator allows.
        allowed = [host for host in environment.network_allowlist if host in self.proxies]
        if allowed != list(environment.network_allowlist):
            environment = environment.model_copy(update={"network_allowlist": allowed})
        await super().start(environment)

    async def _start(self, config: RepoEnvironment, seconds: int) -> None:
        image = self.images.get(config.base_image)
        if image is None:
            raise PermissionError(f"Base image {config.base_image!r} is not approved by the operator")
        name = f"repohive-{uuid4()}"
        endpoints: dict[str, list[str]] = {}
        for host in config.network_allowlist:
            endpoints.setdefault(self.proxies[host], []).append(host)
        client = Docker()
        self.resources.push_async_callback(client.close)
        network_mode = "none"
        if endpoints:
            network = await client.networks.create(
                {"Name": name, "Driver": "bridge", "Internal": True}
            )
            self.resources.push_async_callback(network.delete)
            for proxy, aliases in endpoints.items():
                await network.connect({"Container": proxy, "EndpointConfig": {"Aliases": aliases}})
                self.resources.push_async_callback(
                    network.disconnect, {"Container": proxy, "Force": True}
                )
            network_mode = network.id
        self.container = await client.containers.create(
            {
                "Image": image,
                "Entrypoint": ["sleep"],
                "Cmd": [str(seconds)],
                "WorkingDir": "/work",
                "User": "65532:65532",
                "HostConfig": {
                    "NetworkMode": network_mode,
                    "AutoRemove": True,
                    "ReadonlyRootfs": True,
                    "CapDrop": ["ALL"],
                    "SecurityOpt": ["no-new-privileges"],
                    "PidsLimit": 128,
                    "NanoCpus": 1_000_000_000,
                    "Memory": 1024**3,
                    "MemorySwap": 1024**3,
                    "Tmpfs": {
                        "/tmp": "rw,nosuid,nodev,size=128m",
                        "/work": "rw,nosuid,nodev,size=512m,uid=65532,gid=65532",
                    },
                },
            },
            name=name,
        )
        self.resources.push_async_callback(self._remove, self.container)
        await self.container.start()

    @staticmethod
    async def _remove(container: DockerContainer) -> None:
        try:
            await container.delete(force=True, v=True)
        except DockerError as exc:
            if exc.status != 404:
                raise

    async def _command(self, command: str, data: bytes, timeout: float) -> Result:
        assert self.container
        async with asyncio.timeout(timeout):
            if data:
                # The exec stream has no portable half-close. A regular file gives stdin a real EOF.
                name = f"input-{uuid4()}"
                info = tarfile.TarInfo(name)
                info.size, info.uid, info.gid, info.mode = len(data), 65532, 65532, 0o444
                archive = io.BytesIO()
                with tarfile.open(fileobj=archive, mode="w") as tar:
                    tar.addfile(info, io.BytesIO(data))
                await self.container.put_archive("/tmp", archive.getvalue())
                command = f"exec 0</tmp/{name} && rm -- /tmp/{name} && " + shlex.join(
                    ["sh", "-c", command]
                )
            proc = await self.container.exec(
                self.shell(command), user="65532:65532", workdir="/work"
            )
            output = {1: bytearray(), 2: bytearray()}
            stream = proc.start(timeout=timeout)
            try:
                while message := await stream.read_out():
                    buffer = output[message.stream]
                    buffer.extend(message.data)
                    if len(buffer) > 4_000_000:
                        raise ValueError("Sandbox output limit exceeded")
            finally:
                await stream.close()
            status = await proc.inspect()
            return Result(status["ExitCode"], bytes(output[1]), bytes(output[2]))

    async def _stop(self) -> None:
        await self.resources.aclose()
        self.container = None
