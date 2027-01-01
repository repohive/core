import asyncio
from contextlib import asynccontextmanager, suppress
from functools import partial
from importlib.metadata import version

import httpx
import structlog
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from repohive_billing import StripeBillingService
from repohive_contracts import Mode
from repohive_contracts.workflow import JournalSeq
from repohive_db import Base, Database, RunStep, Tenant
from repohive_db.github_app import signing_credentials
from repohive_github import InstallationTokens, RepoAccess
from repohive_observability import configure_logging, configure_telemetry, correlation
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from temporalio.client import Client

from . import (
    admin,
    alerts,
    auth,
    control_plane,
    mobile_push,
    plan_boards,
    routes,
    sandbox_runner,
    schedules,
    setup_routes,
    sso,
    team,
    webhooks,
)
from .rate_limit import SlidingWindowRateLimiter
from .runs import dispatch
from .runtime import ApiDependencies, MemoryStarter, TemporalStarter, scoped, tenant_ids
from .settings import ApiSettings


async def dispatch_pending(app):
    """Retry committed runs whose workflow start has not been confirmed, across all tenants."""
    request = Request({"type": "http", "app": app, "headers": []})
    pending: list[tuple] = []
    for tid in await tenant_ids(app.state.db, app.state.settings.default_tenant_id):
        async with app.state.db.tenant_session(tid) as s:
            ids = (
                await s.scalars(
                    scoped(s, RunStep)
                    .where(RunStep.seq == JournalSeq.DISPATCH, RunStep.output.is_(None))
                    .with_only_columns(RunStep.run_id)
                )
            ).all()
        pending.extend((run_id, tid) for run_id in ids)
    for run_id, tid in pending:
        try:
            await dispatch(request, run_id, tid)
        except Exception:
            structlog.get_logger().exception("workflow.dispatch.retry_failed", run_id=str(run_id))


async def recover_dispatches(app):
    """Retry committed starts after disconnects and process restarts."""
    while True:
        try:
            await dispatch_pending(app)
        except Exception:
            structlog.get_logger().exception("workflow.recovery.failed")
        await asyncio.sleep(10)


DEFAULT_INSECURE_SECRET_KEY = "dev-insecure-repohive-secret-key-change-in-production"
DEV_SAFE_ENVS = frozenset({"development", "dev", "test", "testing", "local"})


def _validate_production_secret(settings: ApiSettings) -> None:
    env = (settings.repohive_env or "").strip().lower()
    if env in DEV_SAFE_ENVS:
        return
    secret = settings.repohive_secret_key.get_secret_value()
    if secret == DEFAULT_INSECURE_SECRET_KEY or len(secret) < 32:
        raise ValueError(
            "REPOHIVE_SECRET_KEY must be set to a strong secret (>= 32 characters) "
            "when REPOHIVE_ENV is not a local development/test environment"
        )


def create_app(settings: ApiSettings | None = None, deps: ApiDependencies | None = None) -> FastAPI:
    settings = settings or ApiSettings()
    _validate_production_secret(settings)
    deps = deps or ApiDependencies()
    telemetry = configure_telemetry("repohive-api", settings.otlp_endpoint)

    @asynccontextmanager
    async def lifespan(app):
        configure_logging()
        db = deps.database or Database(settings.database_url)
        app.state.db = db
        try:
            if db.engine.dialect.name == "sqlite":
                async with db.engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
            telemetry.instrument(engine=db.engine)
            tid = settings.default_tenant_id
            async with db.tenant_session(tid) as s:
                insert = pg_insert if db.engine.dialect.name == "postgresql" else sqlite_insert
                await s.execute(
                    insert(Tenant)
                    .values(
                        id=tid,
                        slug=f"default-{tid}",
                        mode=Mode.SELF_HOSTED if settings.self_hosted else Mode.CLOUD,
                    )
                    .on_conflict_do_nothing(index_elements=["id"])
                )
            async with httpx.AsyncClient(base_url="https://api.github.com") as client:
                app.state.github_http = deps.github_http_client or client
                app.state.access = deps.repo_access or (
                    lambda i, r: RepoAccess(
                        app.state.github_http,
                        InstallationTokens(
                            app.state.github_http,
                            credentials_resolver=partial(
                                signing_credentials, db, settings, i.tenant_id
                            ),
                        ),
                        i.github_id,
                        r.github_id,
                        r.full_name,
                    )
                )
                app.state.billing = deps.billing
                if not deps.billing and (
                    settings.self_hosted or settings.stripe_api_key.get_secret_value()
                ):
                    app.state.billing = StripeBillingService(
                        db,
                        settings.stripe_prices,
                        api_key=settings.stripe_api_key.get_secret_value(),
                        webhook_secret=settings.stripe_webhook_secret.get_secret_value(),
                        dashboard_url=settings.dashboard_url,
                        is_self_hosted=settings.self_hosted,
                    )
                starter = deps.workflow_starter
                if starter is None and settings.temporal_host:
                    try:
                        async with asyncio.timeout(5):
                            temporal = await Client.connect(
                                settings.temporal_host,
                                namespace=settings.temporal_namespace,
                                lazy=not settings.dev_auth,
                            )
                        starter = TemporalStarter(temporal, settings.temporal_task_queue)
                    except (RuntimeError, TimeoutError):
                        if not settings.dev_auth:
                            raise
                        structlog.get_logger().warning("temporal.unavailable.dev_dispatcher")
                app.state.starter = starter or MemoryStarter()
                app.state.temporal = starter.client if isinstance(starter, TemporalStarter) else None
                recovery = asyncio.create_task(recover_dispatches(app))
                scheduler = asyncio.create_task(schedules.run_schedule_ticker(app))
                try:
                    yield
                finally:
                    recovery.cancel()
                    scheduler.cancel()
                    with suppress(asyncio.CancelledError):
                        await recovery
                    with suppress(asyncio.CancelledError):
                        await scheduler
        finally:
            if deps.database is None:
                await db.engine.dispose()
            telemetry.shutdown()

    app = FastAPI(title="RepoHive API", version=version("repohive-api"), lifespan=lifespan)
    app.state.settings = settings
    app.state.rate_limiter = SlidingWindowRateLimiter()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )

    @app.middleware("http")
    async def log_request(request, call_next):
        with correlation(tenant_id=settings.default_tenant_id):
            response = await call_next(request)
            response.headers.setdefault("X-Content-Type-Options", "nosniff")
            response.headers.setdefault("X-Frame-Options", "DENY")
            response.headers.setdefault(
                "Referrer-Policy", "strict-origin-when-cross-origin"
            )
            response.headers.setdefault(
                "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
            )
            proto = request.headers.get("x-forwarded-proto") or request.url.scheme
            if proto == "https":
                response.headers.setdefault(
                    "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
                )
            structlog.get_logger().info(
                "http.request",
                method=request.method,
                path=request.url.path,
                status=response.status_code,
            )
            return response

    @app.exception_handler(PermissionError)
    async def denied(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.exception_handler(IntegrityError)
    async def conflict(request, exc):
        return JSONResponse({"detail": "Conflicting resource"}, status_code=409)

    @app.exception_handler(httpx.HTTPError)
    async def upstream(request, exc):
        return JSONResponse({"detail": "GitHub request failed"}, status_code=502)

    app.include_router(webhooks.router)
    app.include_router(routes.router)
    app.include_router(plan_boards.router)
    app.include_router(routes.public)
    app.include_router(auth.router)
    app.include_router(admin.router)
    app.include_router(setup_routes.router)
    app.include_router(setup_routes.callback_router)
    app.include_router(setup_routes.public)
    app.include_router(control_plane.router)
    app.include_router(mobile_push.router)
    app.include_router(team.public_router)
    app.include_router(team.router)
    app.include_router(alerts.router)
    app.include_router(schedules.router)
    app.include_router(sandbox_runner.router)
    app.include_router(sso.router)
    app.include_router(sso.public_router)
    app.include_router(sso.scim_router)
    telemetry.instrument(app=app)
    return app
