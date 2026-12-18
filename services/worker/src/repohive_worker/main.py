import asyncio
import base64
import hashlib
import signal
from contextlib import suppress
from uuid import UUID, uuid4

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr
from repohive_db import Database, WorkspaceSettings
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

PROVIDER_TO_FIELD = {
    "openai": ("openai_api_key", "openai_api_key_enc"),
    "anthropic": ("anthropic_api_key", "anthropic_api_key_enc"),
    "openrouter": ("openrouter_api_key", "openrouter_api_key_enc"),
}


def decrypt_workspace_secret(
    secret_key: str, tenant_id: UUID, field: str, ciphertext: str | None
) -> str | None:
    if not ciphertext or not ciphertext.startswith("v1:"):
        return None
    raw = base64.urlsafe_b64decode(ciphertext[3:].encode("ascii"))
    nonce, ct = raw[:12], raw[12:]
    aes = AESGCM(hashlib.sha256(secret_key.encode("utf-8")).digest())
    aad = f"{tenant_id}:{field}".encode("utf-8")
    return aes.decrypt(nonce, ct, aad).decode("utf-8")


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
    secret_key = settings.repohive_secret_key.get_secret_value()
    try:
        telemetry.instrument(engine=db.engine)
        keys = {
            v: base64.b64decode(key.get_secret_value(), validate=True)
            for v, key in settings.provider_wrapping_keys.items()
        }
        vault = ProviderKeyVault(db, keys, settings.provider_key_version) if keys else None

        async def _resolve_llm_key(tenant_id: UUID, provider: str) -> SecretStr | None:
            mapping = PROVIDER_TO_FIELD.get(provider)
            if mapping is not None:
                field_name, col_name = mapping
                async with db.tenant_session(tenant_id) as s:
                    ws = await s.get(WorkspaceSettings, tenant_id)
                    if ws is not None:
                        plaintext = decrypt_workspace_secret(
                            secret_key, tenant_id, field_name, getattr(ws, col_name)
                        )
                        if plaintext:
                            return SecretStr(plaintext)
            if vault is not None:
                return await vault.resolve(tenant_id, provider)
            return None

        async def _resolve_models(tenant_id: UUID) -> list[str]:
            async with db.tenant_session(tenant_id) as s:
                ws = await s.get(WorkspaceSettings, tenant_id)
                if ws is None:
                    return ["openai/gpt-4o-mini"]
                models = [ws.default_model, *(ws.fallback_models_json or [])]
                return [m for m in models if m] or ["openai/gpt-4o-mini"]

        async def _resolve_github_app(tenant_id: UUID) -> tuple[str, str] | None:
            async with db.tenant_session(tenant_id) as s:
                ws = await s.get(WorkspaceSettings, tenant_id)
                if not ws or not ws.github_app_id or not ws.github_private_key_enc:
                    return None
                pem = decrypt_workspace_secret(
                    secret_key, tenant_id, "github_private_key", ws.github_private_key_enc
                )
                if not pem:
                    return None
                return ws.github_app_id, pem

        router = LLMRouter(
            ["openai/gpt-4o-mini"],
            key_resolver=_resolve_llm_key,
            model_resolver=_resolve_models,
            require_resolver=True,
        )
        temporal = await Client.connect(
            settings.temporal_host, namespace=settings.temporal_namespace
        )
        async with httpx.AsyncClient(base_url="https://api.github.com") as client:
            # Live runner clients belong to one worker process. Route their activities back to it.
            private_queue = f"{settings.temporal_task_queue}-sandbox-{uuid4()}"
            acts = AgentActivities(
                db,
                lambda i, r: RepoAccess(
                    client,
                    InstallationTokens(
                        client,
                        credentials_resolver=lambda tid=i.tenant_id: _resolve_github_app(tid),
                    ),
                    i.github_id,
                    r.github_id,
                    r.full_name,
                ),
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
