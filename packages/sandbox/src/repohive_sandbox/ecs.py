from __future__ import annotations

import asyncio
import shlex
from uuid import uuid4

import asyncssh
import boto3
from repohive_contracts.config import RepoEnvironment

from .process import Result
from .runner import IsolatedRunner, ZeroCredentialGuard


class EcsFargateSandboxDriver(IsolatedRunner):
    """Tasks use private ENIs, dedicated egress security groups and a credential-free task definition."""

    def __init__(
        self,
        cluster: str,
        task_definitions: dict[str, str],
        subnets: list[str],
        security_groups: dict[frozenset[str], str],
        *,
        container: str = "sandbox",
        guard: ZeroCredentialGuard | None = None,
    ) -> None:
        super().__init__(guard)
        self.cluster, self.definitions, self.subnets = cluster, task_definitions, subnets
        self.groups, self.container = security_groups, container
        self.ecs = boto3.client("ecs")
        self.arn: str | None = None
        self.ssh: asyncssh.SSHClientConnection | None = None

    async def _start(self, config: RepoEnvironment, seconds: int) -> None:
        definition = self.definitions[config.base_image]
        group = self.groups[frozenset(config.network_allowlist)]
        spec = (
            await asyncio.to_thread(self.ecs.describe_task_definition, taskDefinition=definition)
        )["taskDefinition"]
        containers = spec["containerDefinitions"]
        if (
            spec.get("taskRoleArn")
            or len(containers) != 1
            or spec.get("volumes")
            or containers[0]["name"] != self.container
            or any(
                containers[0].get(k)
                for k in ("secrets", "environmentFiles", "environment", "privileged", "mountPoints")
            )
        ):
            raise PermissionError("Sandbox task definition exposes credentials or host resources")
        host, client = (asyncssh.generate_private_key("ssh-ed25519") for _ in range(2))
        values = {
            "RUNNER_HOST_KEY": host.export_private_key().decode(),
            "RUNNER_CLIENT_KEY": client.export_public_key().decode(),
            "RUNNER_SECONDS": str(seconds),
        }
        result = await asyncio.to_thread(
            self.ecs.run_task,
            cluster=self.cluster,
            launchType="FARGATE",
            clientToken=str(uuid4()),
            taskDefinition=spec["taskDefinitionArn"],
            enableExecuteCommand=False,
            networkConfiguration={
                "awsvpcConfiguration": {
                    "subnets": self.subnets,
                    "securityGroups": [group],
                    "assignPublicIp": "DISABLED",
                }
            },
            overrides={
                "containerOverrides": [
                    {
                        "name": self.container,
                        "command": ["python", "-m", "repohive_sandbox.ecs_executor"],
                        "environment": [{"name": k, "value": v} for k, v in values.items()],
                    }
                ]
            },
        )
        if not result["tasks"]:
            raise RuntimeError("ECS did not start a sandbox task")
        self.arn = result["tasks"][0]["taskArn"]
        while self.remaining() > 0:
            status = await asyncio.to_thread(
                self.ecs.describe_tasks, cluster=self.cluster, tasks=[self.arn]
            )
            task = next(iter(status["tasks"]), {})
            if task.get("lastStatus") == "STOPPED":
                raise RuntimeError("Sandbox task stopped before checkout")
            ips = [
                d["value"]
                for a in task.get("attachments", [])
                for d in a.get("details", [])
                if d["name"] == "privateIPv4Address"
            ]
            if ips and task["lastStatus"] == "RUNNING":
                try:
                    self.ssh = await asyncssh.connect(
                        ips[0],
                        port=8022,
                        username="runner",
                        known_hosts=([host.convert_to_public()], [], []),
                        client_keys=[client],
                        agent_path=None,
                        config=None,
                        connect_timeout=min(5, self.remaining()),
                    )
                    return
                except (OSError, TimeoutError):
                    pass
            await asyncio.sleep(1)

    async def _command(self, command: str, data: bytes, timeout: float) -> Result:
        assert self.ssh
        res = await self.ssh.run(
            shlex.join(self.shell(command)), input=data, encoding=None, timeout=timeout
        )
        if (
            res.returncode is None
            or not isinstance(res.stdout, bytes)
            or not isinstance(res.stderr, bytes)
        ):
            raise RuntimeError("Incomplete response from Fargate executor")
        return Result(res.returncode, res.stdout, res.stderr)

    async def _stop(self) -> None:
        if self.ssh:
            self.ssh.close()
            await self.ssh.wait_closed()
            self.ssh = None
        if self.arn:
            await asyncio.to_thread(self.ecs.stop_task, cluster=self.cluster, task=self.arn)
            self.arn = None
