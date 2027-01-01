import asyncio
import base64
import json
import signal
from contextlib import suppress
from functools import partial
from uuid import UUID, uuid4

import httpx
from pydantic import SecretStr
from repohive_db import Database, SandboxRunnerConfig, WorkspaceSettings
from repohive_db.github_app import signing_credentials
from repohive_db.secrets import decrypt_secret
from repohive_github import InstallationTokens, RepoAccess
from repohive_llm import LLMRouter, ProviderKeyVault
from repohive_observability import configure_logging, configure_telemetry, correlation
from repohive_sandbox import DockerSandboxDriver, E2BSandboxDriver, EcsFargateSandboxDriver
from sqlalchemy import select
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


def build_runner_from_config(settings, cfg: SandboxRunnerConfig, secrets: dict[str, str]):
    conf = dict(cfg.config_json or {})
    if cfg.driver == "ecs":
        cluster = str(conf.get("cluster") or settings.ecs_cluster)
        subnets = [str(x) for x in (conf.get("subnets") or settings.ecs_subnets)]
        task_def = str(conf.get("task_definition") or "")
        images = (
            {k: task_def for k in settings.sandbox_images}
            if task_def
            else dict(settings.sandbox_images)
        )
        sg = str(conf.get("security_group") or settings.ecs_security_group)
        return EcsFargateSandboxDriver(cluster, images, subnets, {frozenset(): sg})
    if cfg.driver == "e2b":
        template = str(conf.get("template") or "")
        templates = (
            {k: template for k in settings.sandbox_images}
            if template
            else dict(settings.sandbox_images)
        )
        return E2BSandboxDriver(templates, api_key=secrets.get("api_key") or None)
    default_img = str(conf.get("default_image") or "")
    images = (
        {k: default_img for k in settings.sandbox_images}
        if default_img
        else dict(settings.sandbox_images)
    )
    return DockerSandboxDriver(images=images, registry_proxies=settings.registry_proxies)


async def resolve_tenant_runner(db: Database, settings, tenant_id: UUID):
    default_factory = runner_factory(settings)
    secret_key = settings.repohive_secret_key.get_secret_value()
    async with db.tenant_session(tenant_id) as s:
        cfg = await s.scalar(
            select(SandboxRunnerConfig).where(
                SandboxRunnerConfig.tenant_id == tenant_id,
                SandboxRunnerConfig.enabled.is_(True),
            )
        )
        if cfg is None:
            return default_factory()
        secrets: dict[str, str] = {}
        if cfg.secret_config_encrypted:
            raw = decrypt_secret(
                secret_key, tenant_id, "sandbox_runner_secrets", cfg.secret_config_encrypted
            )
            if raw:
                with suppress(ValueError):
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        secrets = {str(k): str(v) for k, v in parsed.items() if v}
        return build_runner_from_config(settings, cfg, secrets)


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
                        plaintext = decrypt_secret(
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
                        credentials_resolver=partial(
                            signing_credentials, db, settings, i.tenant_id
                        ),
                    ),
                    i.github_id,
                    r.github_id,
                    r.full_name,
                ),
                runner_factory(settings),
                router,
                sandbox_queue=private_queue,
                self_hosted=settings.self_hosted,
                runner_for_tenant=partial(resolve_tenant_runner, db, settings),
                secret_key=secret_key,
                dashboard_url=settings.dashboard_url,
                default_token_budget=settings.default_run_token_budget,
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
