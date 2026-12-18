import asyncio
import base64
import signal
from contextlib import suppress
from uuid import uuid4

import httpx
from repohive_db import Database
from repohive_github import InstallationTokens, RepoAccess
from repohive_llm import LLMRouter, ProviderKeyVault
from repohive_observability import configure_logging, configure_telemetry, correlation
from repohive_sandbox import DockerSandboxDriver, E2BSandboxDriver, EcsFargateSandboxDriver
from temporalio import activity
from temporalio.client import Client
from temporalio.worker import ActivityInboundInterceptor, ExecuteActivityInput, Interceptor, Worker

from .activities import AgentActivities
from .settings import WorkerSettings
from .workflows import AgentRunWorkflow


class ActivityHeartbeat(ActivityInboundInterceptor):
    async def execute_activity(self, input: ExecuteActivityInput):
        async def tick():
            while True:
                activity.heartbeat()
                await asyncio.sleep(5)

        pulse = asyncio.create_task(tick())
        try:
            ref = input.args[0]
            with correlation(
                run_id=ref.run_id, tenant_id=ref.tenant_id, workflow_id=activity.info().workflow_id
            ):
                return await self.next.execute_activity(input)
        finally:
            pulse.cancel()
            with suppress(asyncio.CancelledError):
                await pulse


class Heartbeats(Interceptor):
    def intercept_activity(self, next):
        return ActivityHeartbeat(next)


def runner_factory(settings):
    if settings.sandbox_driver == "ecs":
        return lambda: EcsFargateSandboxDriver(
            settings.ecs_cluster,
            settings.sandbox_images,
            settings.ecs_subnets,
            {frozenset(): settings.ecs_security_group},
        )
    if settings.sandbox_driver == "e2b":
        return lambda: E2BSandboxDriver(settings.sandbox_images)
    return lambda: DockerSandboxDriver(
        images=settings.sandbox_images, registry_proxies=settings.registry_proxies
    )


async def serve(settings: WorkerSettings):
    configure_logging()
    db = Database(settings.database_url)
    telemetry = configure_telemetry("repohive-worker", settings.otlp_endpoint)
    try:
        telemetry.instrument(engine=db.engine)
        keys = {
            v: base64.b64decode(key.get_secret_value(), validate=True)
            for v, key in settings.provider_wrapping_keys.items()
        }
        vault = ProviderKeyVault(db, keys, settings.provider_key_version) if keys else None
        router = LLMRouter(settings.litellm_models, key_resolver=vault.resolve if vault else None)
        temporal = await Client.connect(
            settings.temporal_host, namespace=settings.temporal_namespace
        )
        async with httpx.AsyncClient(base_url="https://api.github.com") as client:
            tokens = InstallationTokens(
                client, settings.github_app_id, settings.github_private_key_pem.get_secret_value()
            )
            # Live runner clients belong to one worker process. Route their activities back to it.
            private_queue = f"{settings.temporal_task_queue}-sandbox-{uuid4()}"
            acts = AgentActivities(
                db,
                lambda i, r: RepoAccess(client, tokens, i.github_id, r.github_id, r.full_name),
                runner_factory(settings),
                router,
                sandbox_queue=private_queue,
                self_hosted=settings.self_hosted,
            )
            public = Worker(
                temporal,
                task_queue=settings.temporal_task_queue,
                workflows=[AgentRunWorkflow],
                activities=[acts.fetch_base_policy, acts.execute_write_gate, acts.record_usage],
                interceptors=[Heartbeats()],
            )
            private = Worker(
                temporal,
                task_queue=private_queue,
                activities=[
                    acts.provision_sandbox_and_clone,
                    acts.run_agent_loop,
                    acts.run_verify_commands,
                    acts.cleanup_sandbox,
                ],
                interceptors=[Heartbeats()],
            )
            stopping = asyncio.Event()
            loop = asyncio.get_running_loop()
            loop.add_signal_handler(signal.SIGTERM, stopping.set)
            try:
                async with public, private:
                    await stopping.wait()
            finally:
                loop.remove_signal_handler(signal.SIGTERM)
                for ref in list(acts.leases):
                    await acts.cleanup_sandbox(ref)
    finally:
        await db.engine.dispose()
        telemetry.shutdown()


def main():
    asyncio.run(serve(WorkerSettings()))


if __name__ == "__main__":
    main()
