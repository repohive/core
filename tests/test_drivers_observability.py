from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import structlog
from repohive_contracts import RepoEnvironment
from repohive_observability import configure_logging, configure_telemetry, correlation
from repohive_sandbox import (
    DockerSandboxDriver,
    E2BSandboxDriver,
    EcsFargateSandboxDriver,
    ZeroCredentialGuard,
)


async def test_docker_uses_private_bridge_and_removes_proxy(monkeypatch):
    client = MagicMock()
    network, container = AsyncMock(), AsyncMock()
    network.id = "private-network"
    client.networks.create = AsyncMock(return_value=network)
    client.containers.create = AsyncMock(return_value=container)
    client.close = AsyncMock()
    monkeypatch.setattr("repohive_sandbox.docker.Docker", lambda: client)
    runner = DockerSandboxDriver(
        images={"python": "pinned-image"}, registry_proxies={"registry.internal": "mirror"}
    )
    await runner.start(
        RepoEnvironment(base_image="python", network_allowlist=["registry.internal"])
    )
    assert client.networks.create.await_args.args[0]["Internal"]
    settings = client.containers.create.await_args.args[0]
    assert settings["HostConfig"]["NetworkMode"] == "private-network"
    assert settings["HostConfig"]["CapDrop"] == ["ALL"] and settings["User"] == "65532:65532"
    await runner.stop()
    container.delete.assert_awaited_once()
    network.disconnect.assert_awaited_once_with({"Container": "mirror", "Force": True})
    network.delete.assert_awaited_once()


async def test_fargate_rejects_task_role_before_launch(monkeypatch):
    ecs = MagicMock()
    ecs.describe_task_definition.return_value = {
        "taskDefinition": {
            "taskRoleArn": "role-with-credentials",
            "containerDefinitions": [{"name": "sandbox"}],
        }
    }
    monkeypatch.setattr("repohive_sandbox.ecs.boto3.client", lambda _: ecs)
    runner = EcsFargateSandboxDriver(
        "cluster", {"python": "task"}, ["private-subnet"], {frozenset(): "offline-group"}
    )
    with pytest.raises(PermissionError):
        await runner.start(RepoEnvironment(base_image="python"))
    ecs.run_task.assert_not_called()


async def test_e2b_uses_explicit_network_policy(monkeypatch):
    sandbox = AsyncMock()
    create = AsyncMock(return_value=sandbox)
    monkeypatch.setattr("repohive_sandbox.e2b.AsyncSandbox.create", create)
    driver = E2BSandboxDriver(
        {"python": "hardened-template"},
        guard=ZeroCredentialGuard(registry_hosts=frozenset({"registry.internal"})),
    )
    await driver.start(
        RepoEnvironment(base_image="python", network_allowlist=["registry.internal"])
    )
    assert create.await_args.kwargs["network"] == {
        "allow_public_traffic": False,
        "deny_out": ["0.0.0.0/0"],
        "allow_out": ["registry.internal"],
    }
    await driver.stop()
    sandbox.kill.assert_awaited_once()


def test_structured_correlation_and_noop_telemetry(monkeypatch, capsys):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    config = structlog.get_config()
    try:
        configure_logging()
        tenant, run = uuid4(), uuid4()
        with correlation(run_id=run, tenant_id=tenant, workflow_id="workflow"):
            structlog.get_logger().info("verify")
        record = json.loads(capsys.readouterr().out)
        assert (record["run_id"], record["tenant_id"], record["workflow_id"]) == (
            str(run),
            str(tenant),
            "workflow",
        )
    finally:
        structlog.configure(**config)
    telemetry = configure_telemetry("worker")
    with telemetry.tracer.start_as_current_span("run") as span:
        assert not span.is_recording()
    telemetry.meter.create_counter("runs").add(1)
    telemetry.shutdown()


async def test_docker_runs_offline_when_no_registry_proxy_is_configured(monkeypatch):
    client = MagicMock()
    container = AsyncMock()
    client.networks.create = AsyncMock()
    client.containers.create = AsyncMock(return_value=container)
    client.close = AsyncMock()
    monkeypatch.setattr("repohive_sandbox.docker.Docker", lambda: client)
    runner = DockerSandboxDriver(images={"python:3.12-slim": "repohive/sandbox:latest"})
    await runner.start(
        RepoEnvironment(
            base_image="python:3.12-slim",
            network_allowlist=["pypi.org", "files.pythonhosted.org"],
        )
    )
    client.networks.create.assert_not_awaited()
    settings = client.containers.create.await_args.args[0]
    assert settings["Image"] == "repohive/sandbox:latest"
    assert settings["HostConfig"]["NetworkMode"] == "none"
    await runner.stop()


async def test_docker_rejects_base_image_not_approved_by_operator(monkeypatch):
    monkeypatch.setattr("repohive_sandbox.docker.Docker", lambda: MagicMock())
    runner = DockerSandboxDriver(images={"python:3.12-slim": "repohive/sandbox:latest"})
    with pytest.raises(PermissionError, match="not approved"):
        await runner.start(RepoEnvironment(base_image="evil:latest"))
