import asyncio
import hmac
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Protocol
from uuid import UUID

import httpx
from fastapi import Depends, HTTPException, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from repohive_billing import StripeBillingService
from repohive_contracts.workflow import RunRef
from repohive_db import (
    Database,
    GithubInstallation,
    Repository,
    Tenant,
    TenantMembership,
    User,
    UserSession,
)
from repohive_github import RepoAccess
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from .security import SESSION_COOKIE_NAME, hash_session_token, parse_session_tenant
from .settings import ApiSettings

SESSION_TOKEN_RE = re.compile(r"rs_[a-f0-9]{32}_[A-Za-z0-9_-]{43}")


def extract_session_cookies(request: Request) -> list[str]:
    raw = ";".join(request.headers.getlist("cookie"))
    if len(raw) > 8192 or any(c in raw for c in "\r\n"):
        return []
    tokens: list[str] = []
    for part in raw.split(";"):
        name, sep, value = part.partition("=")
        if sep and name.strip() == SESSION_COOKIE_NAME:
            val = value.strip()
            if SESSION_TOKEN_RE.fullmatch(val) and val not in tokens:
                tokens.append(val)
    fallback = request.cookies.get(SESSION_COOKIE_NAME)
    if fallback and fallback not in tokens and SESSION_TOKEN_RE.fullmatch(fallback):
        tokens.append(fallback)
    return tokens


class WorkflowStarter(Protocol):
    async def start(self, workflow_id: str, ref: RunRef) -> None: ...


class WorkflowNotRunning(Exception):
    """The workflow does not exist or has already closed, so it cannot be signaled."""


class WorkflowUnavailable(Exception):
    """Temporal could not be reached to deliver the signal or cancellation."""


class TemporalStarter:
    def __init__(self, client: Client, queue: str):
        self.client, self.queue = client, queue

    async def start(self, workflow_id: str, ref: RunRef) -> None:
        try:
            await self.client.start_workflow(
                "AgentRunWorkflow",
                ref,
                id=workflow_id,
                task_queue=self.queue,
                rpc_timeout=timedelta(seconds=5),
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
            )
        except WorkflowAlreadyStartedError:
            pass

    async def _deliver(self, workflow_id: str, action: str, *args: str) -> None:
        handle = self.client.get_workflow_handle(workflow_id)
        try:
            async with asyncio.timeout(5):
                if action == "signal":
                    await handle.signal("approve_write", args[0], rpc_timeout=timedelta(seconds=5))
                else:
                    await handle.cancel(rpc_timeout=timedelta(seconds=5))
        except RPCError as exc:
            if exc.status == RPCStatusCode.NOT_FOUND:
                raise WorkflowNotRunning(workflow_id) from exc
            raise WorkflowUnavailable(workflow_id) from exc
        except (TimeoutError, OSError) as exc:
            raise WorkflowUnavailable(workflow_id) from exc

    async def approve(self, workflow_id: str, login: str) -> None:
        """Resume a run paused at the write approval gate as ``login``."""
        await self._deliver(workflow_id, "signal", login)

    async def cancel(self, workflow_id: str) -> None:
        """Cancel a run, for example one rejected at the write approval gate."""
        await self._deliver(workflow_id, "cancel")


class MemoryStarter:
    """In-process stand-in used without Temporal. Records approvals and cancellations."""

    def __init__(self):
        self.runs: dict[str, RunRef] = {}
        self.approvals: dict[str, str] = {}
        self.canceled: set[str] = set()

    async def start(self, workflow_id: str, ref: RunRef) -> None:
        self.runs.setdefault(workflow_id, ref)

    def _running(self, workflow_id: str) -> None:
        if workflow_id not in self.runs or workflow_id in self.canceled:
            raise WorkflowNotRunning(workflow_id)

    async def approve(self, workflow_id: str, login: str) -> None:
        self._running(workflow_id)
        self.approvals[workflow_id] = login

    async def cancel(self, workflow_id: str) -> None:
        self._running(workflow_id)
        self.canceled.add(workflow_id)


@dataclass
class ApiDependencies:
    database: Database | None = None
    workflow_starter: WorkflowStarter | None = None
    repo_access: Callable[[GithubInstallation, Repository], RepoAccess] | None = None
    billing: StripeBillingService | None = None
    github_http_client: httpx.AsyncClient | None = None


async def resolve_user_session(request: Request, raw_token: str) -> bool:
    tid = parse_session_tenant(raw_token)
    if tid is None:
        return False
    token_hash = hash_session_token(raw_token)
    now = datetime.now(UTC)
    async with request.app.state.db.tenant_session(tid) as s:
        row = await s.scalar(
            select(UserSession).where(
                UserSession.tenant_id == tid, UserSession.token_hash == token_hash
            )
        )
        if row is None:
            return False
        exp = row.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=UTC)
        if exp <= now:
            return False
        membership = await s.scalar(
            select(TenantMembership).where(
                TenantMembership.tenant_id == tid,
                TenantMembership.user_id == row.user_id,
            )
        )
        if membership is None:
            return False
        request.state.tenant_id = row.tenant_id
        request.state.user_id = row.user_id
        request.state.session_id = row.id
        request.state.role = membership.role
        return True


async def authenticate(
    request: Request,
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Security(HTTPBearer(auto_error=False))
    ],
) -> None:
    settings = request.app.state.settings
    if credentials:
        token = settings.api_bearer_token
        if token and token.get_secret_value():
            if hmac.compare_digest(
                credentials.credentials.encode(), token.get_secret_value().encode()
            ):
                request.state.tenant_id = settings.default_tenant_id
                request.state.user_id = None
                request.state.session_id = None
                return
        if await resolve_user_session(request, credentials.credentials):
            return
        raise HTTPException(
            401, "Invalid authentication credentials", headers={"WWW-Authenticate": "Bearer"}
        )

    cookie_candidates = extract_session_cookies(request)
    for cookie_token in cookie_candidates:
        if await resolve_user_session(request, cookie_token):
            return

    if settings.dev_auth and not (
        settings.api_bearer_token and settings.api_bearer_token.get_secret_value()
    ):
        request.state.tenant_id = settings.default_tenant_id
        request.state.user_id = None
        request.state.session_id = None
        return

    raise HTTPException(401, "Authentication required", headers={"WWW-Authenticate": "Bearer"})


async def tenant_ids(db: Database, default_tenant_id: UUID) -> set[UUID]:
    # FORCE RLS can hide tenants in an unscoped session. Users are global.
    async with db.raw_session() as s:
        ids = set(await s.scalars(select(Tenant.id)))
        defaults = select(User.default_tenant_id).where(User.default_tenant_id.is_not(None))
        ids.update(await s.scalars(defaults.distinct()))
    return ids | {default_tenant_id}


def is_superadmin(user: User | None, settings: ApiSettings) -> bool:
    if user is None:
        return False
    email_match = (
        user.email_verified_at is not None
        and user.email.strip().lower() in settings.admin_emails
    )
    login_match = (
        user.github_login is not None
        and user.github_login.strip().lower() in settings.admin_logins
    )
    return email_match or login_match


async def require_superadmin(request: Request, _: Annotated[None, Depends(authenticate)]) -> None:
    uid = request.state.user_id
    async with request.app.state.db.raw_session() as s:
        user = await s.get(User, uid) if uid else None
    if not is_superadmin(user, request.app.state.settings):
        raise HTTPException(403, "Super-admin access required")
    request.state.admin_user = user


async def workspace_access(request: Request, _: Annotated[None, Depends(authenticate)]) -> None:
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        tid = request.state.tenant_id
        async with request.app.state.db.tenant_session(tid) as s:
            if await s.scalar(select(Tenant.suspended_at).where(Tenant.id == tid)):
                raise HTTPException(403, "Workspace suspended")


def require_role(*allowed_roles: str):
    """FastAPI dependency enforcing Workspace TenantMembership.role on mutating routes."""
    normalized = set(allowed_roles)
    if "maintainer" in normalized:
        normalized.add("member")

    async def _check_role(
        request: Request, _: Annotated[None, Depends(workspace_access)]
    ) -> None:
        uid = getattr(request.state, "user_id", None)
        if uid is None:
            # Machine bearer token or dev_auth mode
            return
        role = getattr(request.state, "role", None)
        if role is None:
            tid = request.state.tenant_id
            async with request.app.state.db.tenant_session(tid) as s:
                membership = await s.scalar(
                    select(TenantMembership).where(
                        TenantMembership.tenant_id == tid,
                        TenantMembership.user_id == uid,
                    )
                )
                role = membership.role if membership else None
                request.state.role = role
        if role not in normalized:
            raise HTTPException(
                403,
                "Insufficient workspace role for this action",
            )

    return Depends(_check_role)


require_owner = require_role("owner")
require_maintainer = require_role("owner", "maintainer")


async def session(request: Request) -> AsyncIterator[AsyncSession]:
    tid = getattr(request.state, "tenant_id", None) or request.app.state.settings.default_tenant_id
    async with request.app.state.db.tenant_session(tid) as s:
        yield s


Session = Annotated[AsyncSession, Depends(session)]


def scoped(s, model):
    return select(model).where(model.tenant_id == s.info["tenant_id"])


async def lookup(s, model, row_id: UUID):
    row = await s.scalar(scoped(s, model).where(model.id == row_id))
    if row is None:
        raise HTTPException(404, f"{model.__name__} not found")
    return row
