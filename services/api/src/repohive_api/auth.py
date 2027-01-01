from __future__ import annotations

import asyncio
import hmac
import re
import secrets
import smtplib
import time
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Annotated
from urllib.parse import unquote, urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, Security
from fastapi.responses import RedirectResponse
from fastapi.security import APIKeyCookie
from pydantic import Field
from repohive_contracts import (
    AuthResponseDTO,
    Mode,
    SetupItemDTO,
    SetupStatusDTO,
    SetupStepDTO,
    TenantDTO,
    UserDTO,
)
from repohive_contracts.api import InstallationSummaryDTO
from repohive_contracts.core import Contract
from repohive_db import (
    EmailVerificationToken,
    GithubInstallation,
    PasswordResetToken,
    ProviderKey,
    Repository,
    SsoDomainRoute,
    Tenant,
    TenantMembership,
    TenantSlugRoute,
    User,
    UserSession,
    WorkspaceSettings,
)
from repohive_db.github_app import github_app_credentials
from sqlalchemy import delete, func, select

from .control_plane import seed_dev_workspace_data
from .runtime import authenticate, extract_session_cookies, is_superadmin, resolve_user_session
from .security import (
    SESSION_COOKIE_NAME,
    SESSION_TTL_DAYS,
    hash_password,
    hash_session_token,
    issue_session_token,
    parse_session_tenant,
    sign_state,
    verify_password,
    verify_state,
)
from .settings import ApiSettings

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return (cleaned[:32] or "workspace") + "-" + secrets.token_hex(3)


def _user_dto(user: User) -> UserDTO:
    return UserDTO(
        id=user.id,
        email=user.email,
        name=user.name,
        github_login=user.github_login,
        avatar_url=user.avatar_url,
        email_verified=user.email_verified_at is not None,
        email_verified_at=user.email_verified_at,
        created_at=user.created_at,
    )


def _cookie_secure(settings: ApiSettings) -> bool:
    return bool(settings.auth_cookie_domain) or settings.dashboard_url.startswith("https://")


def _set_session_cookie(response: Response, token: str, settings: ApiSettings) -> None:
    secure = _cookie_secure(settings)
    if settings.auth_cookie_domain:
        # Expire any stale host-only cookie so browsers never send duplicate repohive_session cookies.
        response.delete_cookie(
            key=SESSION_COOKIE_NAME,
            path="/",
            domain=None,
            secure=secure,
            httponly=True,
            samesite="lax",
        )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=secure,
        domain=settings.auth_cookie_domain or None,
        max_age=SESSION_TTL_DAYS * 86400,
        path="/",
    )


def _clear_session_cookies(response: Response, settings: ApiSettings) -> None:
    secure = _cookie_secure(settings)
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        domain=None,
        secure=secure,
        httponly=True,
        samesite="lax",
    )
    if settings.auth_cookie_domain:
        response.delete_cookie(
            key=SESSION_COOKIE_NAME,
            path="/",
            domain=settings.auth_cookie_domain,
            secure=secure,
            httponly=True,
            samesite="lax",
        )


async def compute_setup_status(s, settings: ApiSettings) -> SetupStatusDTO:
    tid = s.info["tenant_id"]
    ws = await s.get(WorkspaceSettings, tid)
    installations = (
        await s.scalars(
            select(GithubInstallation)
            .where(GithubInstallation.tenant_id == tid)
            .order_by(GithubInstallation.github_id)
        )
    ).all()
    repos_total = (
        await s.scalar(
            select(func.count()).select_from(Repository).where(Repository.tenant_id == tid)
        )
        or 0
    )
    repos_activated = (
        await s.scalar(
            select(func.count())
            .select_from(Repository)
            .where(Repository.tenant_id == tid, Repository.enabled.is_(True))
        )
        or 0
    )

    provider_key_count = (
        await s.scalar(
            select(func.count()).select_from(ProviderKey).where(ProviderKey.tenant_id == tid)
        )
        or 0
    )

    server = github_app_credentials(settings)
    app = github_app_credentials(settings, ws)
    github_connected = bool(app.source == "workspace" and app.webhook_secret) or (
        server.configured and any(i.suspended_at is None for i in installations)
    )
    github_app_slug = app.app_slug if app.configured else None
    install_url = None
    if server.configured:
        state = sign_state(
            settings.repohive_secret_key.get_secret_value(),
            {"tenant_id": str(tid), "kind": "github_install"},
        )
        query = urlencode({"state": state})
        install_url = f"https://github.com/apps/{server.app_slug}/installations/new?{query}"

    llm_configured = bool(
        provider_key_count > 0
        or (
            ws
            and (
                ws.openai_api_key_enc
                or ws.anthropic_api_key_enc
                or ws.openrouter_api_key_enc
            )
        )
    )
    self_dogfood_repo = ws.self_dogfood_repo if ws else None
    self_dogfood_active = bool(self_dogfood_repo)

    steps = [
        SetupStepDTO(
            key="github",
            label="Connect GitHub App",
            done=github_connected,
            detail=(
                f"Connected ({github_app_slug})"
                if github_connected and github_app_slug
                else ("Connected" if github_connected else "Install or register your GitHub App")
            ),
        ),
        SetupStepDTO(
            key="llm",
            label="Configure LLM Routing",
            done=llm_configured,
            detail=(
                f"BYOK configured ({ws.default_model})"
                if llm_configured and ws
                else "Add an OpenAI, Anthropic, or OpenRouter key"
            ),
        ),
        SetupStepDTO(
            key="repos",
            label="Activate Repositories",
            done=repos_activated > 0,
            detail=(
                f"{repos_activated} of {repos_total} repositories active"
                if repos_total > 0
                else "Select a repository and deploy .agents/ config"
            ),
        ),
        SetupStepDTO(
            key="dogfood",
            label="Self-Dogfood Bots",
            done=self_dogfood_active,
            detail=(
                f"Active on {self_dogfood_repo}"
                if self_dogfood_repo
                else "Optional: let RepoHive maintain its own repository"
            ),
        ),
    ]
    items = [
        SetupItemDTO(
            key="github_app",
            label="GitHub App",
            configured=github_connected,
            detail=(
                f"Connected ({github_app_slug})"
                if github_connected and github_app_slug
                else ("Connected" if github_connected else "Not configured")
            ),
            href="/dashboard/settings?tab=github",
        ),
        SetupItemDTO(
            key="llm_provider",
            label="LLM Provider",
            configured=llm_configured,
            detail=(
                ws.default_model if llm_configured and ws else "Not configured"
            ),
            href="/dashboard/settings?tab=llm",
        ),
        SetupItemDTO(
            key="repositories",
            label="Repositories",
            configured=repos_activated > 0,
            detail=(
                f"{repos_activated} active"
                if repos_activated > 0
                else "Not configured"
            ),
            href="/dashboard/repos",
        ),
    ]
    return SetupStatusDTO(
        github_configured=github_connected,
        self_hosted=settings.self_hosted,
        api_public_url=settings.api_public_url,
        cloud_github_app_configured=server.configured,
        github_install_url=install_url,
        github_installations=[
            InstallationSummaryDTO(
                id=i.id,
                github_id=i.github_id,
                account_login=i.account_login,
                suspended_at=i.suspended_at,
                configure_url=f"https://github.com/settings/installations/{i.github_id}",
            )
            for i in installations
        ],
        connected_repo_count=repos_total,
        github_connected=github_connected,
        github_app_slug=github_app_slug,
        llm_configured=llm_configured,
        llm_mode="byok",
        repos_total=repos_total,
        repos_activated=repos_activated,
        self_dogfood_active=self_dogfood_active,
        self_dogfood_repo=self_dogfood_repo,
        completed=github_connected and llm_configured and repos_activated > 0,
        steps=steps,
        items=items,
    )


class SignupInput(Contract):
    email: str = Field(min_length=5, max_length=255)
    password: str = Field(min_length=8, max_length=128)
    name: str = Field(min_length=1, max_length=120)
    workspace_name: str | None = Field(default=None, max_length=120)


class LoginInput(Contract):
    email: str = Field(min_length=5, max_length=255)
    password: str = Field(min_length=1, max_length=128)


OAUTH_STATE_COOKIE_NAME = "repohive_oauth_state"
OAUTH_STATE_TTL_SECONDS = 600


async def _check_enforce_sso(db, *, email: str, tenant_id: UUID | None = None) -> None:
    """Reject password/GitHub login if the user's email domain or tenant enforces SSO."""
    domain = email.strip().lower().split("@", 1)[1] if "@" in email else ""
    async with db.raw_session() as raw:
        if domain:
            route = await raw.scalar(
                select(SsoDomainRoute).where(
                    SsoDomainRoute.domain == domain,
                    SsoDomainRoute.enabled.is_(True),
                    SsoDomainRoute.enforce_sso.is_(True),
                    SsoDomainRoute.verified.is_(True),
                )
            )
            if route is not None:
                raise HTTPException(
                    403,
                    "Single Sign-On (SSO) is enforced for this domain. Sign in with SSO.",
                )
        if tenant_id is not None:
            t_route = await raw.scalar(
                select(SsoDomainRoute).where(
                    SsoDomainRoute.tenant_id == tenant_id,
                    SsoDomainRoute.enabled.is_(True),
                    SsoDomainRoute.enforce_sso.is_(True),
                    SsoDomainRoute.verified.is_(True),
                )
            )
            if t_route is not None:
                raise HTTPException(
                    403,
                    "Single Sign-On (SSO) is enforced for this workspace. Sign in with SSO.",
                )


def _set_oauth_state_cookie(response: Response, nonce: str, settings: ApiSettings) -> None:
    secure = settings.dashboard_url.startswith("https://") or settings.api_public_url.startswith(
        "https://"
    )
    response.set_cookie(
        key=OAUTH_STATE_COOKIE_NAME,
        value=nonce,
        httponly=True,
        samesite="lax",
        secure=secure,
        max_age=OAUTH_STATE_TTL_SECONDS,
        path="/",
        domain=settings.auth_cookie_domain or None,
    )


def _clear_oauth_state_cookie(response: Response, settings: ApiSettings) -> None:
    response.delete_cookie(
        key=OAUTH_STATE_COOKIE_NAME,
        path="/",
        domain=settings.auth_cookie_domain or None,
    )


@router.post("/signup", response_model=AuthResponseDTO, status_code=201)
async def signup(request: Request, response: Response, data: SignupInput):
    email = data.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(422, "Enter a valid email address")

    settings = request.app.state.settings
    db = request.app.state.db
    request.app.state.rate_limiter.check(
        request,
        scope="auth:signup",
        limit=settings.rate_limit_auth_per_minute,
        account_key=email,
    )

    async with db.raw_session() as raw:
        existing = await raw.scalar(select(User).where(User.email == email))
        if existing is not None:
            raise HTTPException(409, "An account with this email already exists")

    tid = uuid4()
    async with db.tenant_session(tid) as s:
        tenant = Tenant(
            id=tid,
            slug=_slugify(data.workspace_name or data.name),
            mode=Mode.SELF_HOSTED if settings.self_hosted else Mode.CLOUD,
        )
        user = User(
            id=uuid4(),
            email=email,
            name=data.name.strip(),
            password_hash=hash_password(data.password),
            default_tenant_id=tid,
        )
        s.add(tenant)
        s.add(user)
        await s.flush()
        token, token_hash, expires_at = issue_session_token(tid)
        s.add(TenantSlugRoute(slug=tenant.slug, tenant_id=tid))
        s.add(TenantMembership(tenant_id=tid, user_id=user.id, role="owner"))
        s.add(WorkspaceSettings(tenant_id=tid))
        s.add(
            UserSession(
                tenant_id=tid,
                user_id=user.id,
                token_hash=token_hash,
                expires_at=expires_at,
            )
        )
        await s.flush()
        if settings.seed_demo_data and settings.repohive_env.lower() != "production":
            await seed_dev_workspace_data(s, actor_email=email)
        onboarding = await compute_setup_status(s, settings)

    await _issue_and_send_verification(db, settings, user.id, email)
    _set_session_cookie(response, token, settings)
    return AuthResponseDTO(
        is_admin=is_superadmin(user, settings),
        user=_user_dto(user),
        tenant=TenantDTO.model_validate(tenant),
        role="owner",
        access_token=token,
        onboarding=onboarding,
    )


@router.post("/login", response_model=AuthResponseDTO)
async def login(request: Request, response: Response, data: LoginInput):
    email = data.email.strip().lower()
    settings = request.app.state.settings
    db = request.app.state.db
    request.app.state.rate_limiter.check(
        request,
        scope="auth:login",
        limit=settings.rate_limit_auth_per_minute,
        account_key=email,
    )

    async with db.raw_session() as raw:
        user = await raw.scalar(select(User).where(User.email == email))
        if user is None or not verify_password(data.password, user.password_hash):
            raise HTTPException(401, "Invalid email or password")
        tid = user.default_tenant_id
    await _check_enforce_sso(db, email=email, tenant_id=tid)
    if tid is None:
        raise HTTPException(403, "You are not a member of any active workspace")
    token, token_hash, expires_at = issue_session_token(tid)
    async with db.tenant_session(tid) as s:
        tenant = await s.get(Tenant, tid)
        if tenant is None:
            raise HTTPException(404, "Workspace not found")
        membership = await s.scalar(
            select(TenantMembership).where(
                TenantMembership.tenant_id == tid, TenantMembership.user_id == user.id
            )
        )
        if membership is None:
            raise HTTPException(403, "You are no longer a member of this workspace")
        role = membership.role
        s.add(
            UserSession(
                tenant_id=tid,
                user_id=user.id,
                token_hash=token_hash,
                expires_at=expires_at,
            )
        )
        await s.flush()
        onboarding = await compute_setup_status(s, settings)

    _set_session_cookie(response, token, settings)
    return AuthResponseDTO(
        is_admin=is_superadmin(user, settings),
        user=_user_dto(user),
        tenant=TenantDTO.model_validate(tenant),
        role=role,
        access_token=token,
        onboarding=onboarding,
    )


class LogoutResponse(Contract):
    status: str


@router.post("/logout", response_model=LogoutResponse)
async def logout(request: Request, response: Response):
    tokens = extract_session_cookies(request)
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        bearer = auth_header[7:].strip()
        if bearer and bearer not in tokens:
            tokens.append(bearer)

    for raw_token in tokens:
        tid = parse_session_tenant(raw_token)
        if tid is not None:
            async with request.app.state.db.tenant_session(tid) as s:
                await s.execute(
                    delete(UserSession).where(
                        UserSession.tenant_id == tid,
                        UserSession.token_hash == hash_session_token(raw_token),
                    )
                )

    settings = request.app.state.settings
    _clear_session_cookies(response, settings)
    return LogoutResponse(status="logged_out")


class WorkspaceSessionDTO(Contract):
    user_id: UUID
    tenant_id: UUID


workspace_cookie = APIKeyCookie(
    name=SESSION_COOKIE_NAME, scheme_name="WorkspaceCookie", auto_error=False
)


def _single_session_cookie(request: Request, token: str) -> bool:
    raw = ";".join(request.headers.getlist("cookie"))
    if len(raw) > 8192 or any(c in raw for c in "\r\n,"):
        return False
    if not re.fullmatch(r"rs_[a-f0-9]{32}_[A-Za-z0-9_-]{43}", token):
        return False
    # Framework cookie dictionaries can silently collapse duplicate names.
    matches = [
        part.strip()
        for part in raw.split(";")
        if part.partition("=")[0].strip() == SESSION_COOKIE_NAME
    ]
    return matches == [f"{SESSION_COOKIE_NAME}={token}"]


@router.get(
    "/session",
    response_model=WorkspaceSessionDTO,
    responses={401: {"description": "Missing or invalid workspace session"}},
)
async def workspace_session(
    request: Request,
    response: Response,
    token: Annotated[str | None, Security(workspace_cookie)],
):
    # A navigation check requires one user cookie. Do not fall back to dev
    # authentication, a service bearer or any caller-supplied identity.
    headers = {"Cache-Control": "private, no-store", "Vary": "Cookie, Authorization"}
    raw_cookie = ";".join(request.headers.getlist("cookie"))
    if "authorization" in request.headers or len(raw_cookie) > 8192 or any(c in raw_cookie for c in "\r\n"):
        raise HTTPException(401, "A valid workspace session is required", headers=headers)
    candidates = extract_session_cookies(request)
    matched_token: str | None = None
    for candidate in candidates:
        if await resolve_user_session(request, candidate):
            if request.state.user_id.int and request.state.tenant_id.int:
                matched_token = candidate
                break
    if matched_token is None:
        raise HTTPException(401, "A valid workspace session is required", headers=headers)
    settings = request.app.state.settings
    if len(candidates) > 1 and settings.auth_cookie_domain:
        # Self-heal duplicate cookies by expiring any stale host-only cookie.
        response.delete_cookie(
            key=SESSION_COOKIE_NAME,
            path="/",
            domain=None,
            secure=_cookie_secure(settings),
            httponly=True,
            samesite="lax",
        )
    response.headers.update(headers)
    return WorkspaceSessionDTO(user_id=request.state.user_id, tenant_id=request.state.tenant_id)


@router.get("/me", response_model=AuthResponseDTO, dependencies=[Depends(authenticate)])
async def me(request: Request):
    settings = request.app.state.settings
    db = request.app.state.db
    tid: UUID = request.state.tenant_id
    user_id: UUID | None = getattr(request.state, "user_id", None)

    async with db.tenant_session(tid) as s:
        tenant = await s.get(Tenant, tid)
        if tenant is None:
            raise HTTPException(404, "Workspace not found")
        user = await s.get(User, user_id) if user_id else None
        onboarding = await compute_setup_status(s, settings)
        role = "owner"
        if user is not None:
            membership = await s.scalar(
                select(TenantMembership).where(
                    TenantMembership.tenant_id == tid, TenantMembership.user_id == user.id
                )
            )
            role = membership.role if membership else "member"

    if user is None:
        user_dto = UserDTO(
            id=UUID(int=0),
            email="service@repohive.local",
            name="Workspace Admin",
            created_at=tenant.created_at,
        )
    else:
        user_dto = _user_dto(user)

    return AuthResponseDTO(
        is_admin=is_superadmin(user, settings),
        user=user_dto,
        tenant=TenantDTO.model_validate(tenant),
        role=role,
        access_token=None,
        onboarding=onboarding,
    )


def _oauth_path_is_safe(path: str) -> bool:
    """Reject auth-entry, API and traversal paths after one percent-decoding pass."""
    decoded = unquote(path)
    return not (
        "//" in decoded
        or any(c in "\\%?#" or ord(c) < 32 or ord(c) == 127 for c in decoded)
        or any(part in {".", ".."} for part in decoded.split("/"))
        or re.match(r"^/(login|signup|api|_next)(/|$)", decoded, re.IGNORECASE)
    )


def _oauth_destination(value: str | None, settings: ApiSettings) -> str:
    dashboard = settings.dashboard_url.rstrip("/")
    default = f"{dashboard}/dashboard"
    if not isinstance(value, str) or not value or any(ord(c) <= 32 or ord(c) == 127 for c in value):
        return default
    # Protocol-relative and backslash forms are never destinations. Check the raw
    # value too, so an encoded separator cannot hide behind decoding differences.
    if value.startswith("//") or "\\" in value or "\\" in unquote(value):
        return default
    try:
        target = urlsplit(value)
    except ValueError:
        return default
    if value.startswith("/"):
        # Keep the original spelling and query for navigation.
        return dashboard + value if _oauth_path_is_safe(target.path) else default
    if (
        target.scheme not in {"http", "https"}
        or not target.netloc
        or target.username is not None
        or target.password is not None
    ):
        return default
    default_port = ":443" if target.scheme == "https" else ":80"
    authority = target.netloc.lower().removesuffix(default_port)
    for allowed in (dashboard, *settings.cors_origins):
        origin = urlsplit(allowed)
        if target.scheme == origin.scheme and authority == origin.netloc.lower().removesuffix(
            default_port
        ):
            if not _oauth_path_is_safe(target.path):
                # The operator console is served at the root of the admin.* host; /admin is a 404.
                landing = "/" if (origin.hostname or "").startswith("admin.") else "/dashboard"
                return urlunsplit((origin.scheme, origin.netloc, landing, "", ""))
            return urlunsplit(
                (origin.scheme, origin.netloc, target.path, target.query, target.fragment)
            )
    return default


@router.get("/github/start")
async def github_oauth_start(
    request: Request, next_path: str = Query(default="/dashboard"), return_to: str | None = None
):
    settings = request.app.state.settings
    if (
        not settings.github_oauth_client_id
        or not settings.github_oauth_client_secret.get_secret_value()
    ):
        raise HTTPException(
            503,
            "GitHub OAuth is not configured on this server. Set GITHUB_OAUTH_CLIENT_ID and "
            "GITHUB_OAUTH_CLIENT_SECRET, or sign in with email and password.",
        )
    nonce = secrets.token_urlsafe(24)
    state = sign_state(
        settings.repohive_secret_key.get_secret_value(),
        {
            "nonce": nonce,
            "exp": int(time.time()) + OAUTH_STATE_TTL_SECONDS,
            "next": _oauth_destination(return_to if return_to is not None else next_path, settings),
        },
    )
    callback_url = f"{settings.api_public_url.rstrip('/')}/api/v1/auth/github/callback"
    params = urlencode(
        {
            "client_id": settings.github_oauth_client_id,
            "redirect_uri": callback_url,
            "scope": "read:user user:email",
            "state": state,
        }
    )
    redirect = RedirectResponse(
        f"https://github.com/login/oauth/authorize?{params}", status_code=302
    )
    _set_oauth_state_cookie(redirect, nonce, settings)
    return redirect


async def exchange_github_code(
    client: httpx.AsyncClient, client_id: str, client_secret: str, code: str, redirect_uri: str
) -> str | None:
    response = await client.post(
        "https://github.com/login/oauth/access_token",
        headers={"Accept": "application/json"},
        json={
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "redirect_uri": redirect_uri,
        },
    )
    response.raise_for_status()
    data = response.json()
    token = data.get("access_token") if isinstance(data, dict) else None
    return token if isinstance(token, str) else None


@router.get("/github/callback")
async def github_oauth_callback(request: Request, code: str = Query(...), state: str = Query(...)):
    settings = request.app.state.settings
    secret = settings.repohive_secret_key.get_secret_value()
    parsed = verify_state(secret, state)
    if parsed is None:
        raise HTTPException(400, "Invalid OAuth state")
    exp = parsed.get("exp")
    if not isinstance(exp, int) or int(time.time()) > exp:
        raise HTTPException(400, "OAuth state has expired")
    state_nonce = parsed.get("nonce")
    cookie_nonce = request.cookies.get(OAUTH_STATE_COOKIE_NAME)
    if (
        not isinstance(state_nonce, str)
        or not state_nonce
        or not cookie_nonce
        or not hmac.compare_digest(cookie_nonce, state_nonce)
    ):
        raise HTTPException(400, "Invalid OAuth state cookie")
    if (
        not settings.github_oauth_client_id
        or not settings.github_oauth_client_secret.get_secret_value()
    ):
        raise HTTPException(503, "GitHub OAuth is not configured")

    client: httpx.AsyncClient = request.app.state.github_http
    gh_token = await exchange_github_code(
        client,
        settings.github_oauth_client_id,
        settings.github_oauth_client_secret.get_secret_value(),
        code,
        f"{settings.api_public_url.rstrip('/')}/api/v1/auth/github/callback",
    )
    if not gh_token:
        raise HTTPException(400, "GitHub OAuth exchange failed")

    headers = {"Authorization": f"Bearer {gh_token}", "Accept": "application/vnd.github+json"}
    profile_response = await client.get("https://api.github.com/user", headers=headers)
    profile_response.raise_for_status()
    profile = profile_response.json()
    gh_login = profile.get("login")
    if not isinstance(gh_login, str) or not gh_login:
        raise HTTPException(400, "GitHub profile is missing a login")

    # Only trust verified email addresses from GitHub /user/emails (RH-02).
    profile_email = profile.get("email")
    email: str | None = (
        profile_email.strip()
        if isinstance(profile_email, str) and "@" in profile_email
        else None
    )
    if not email:
        emails_resp = await client.get("https://api.github.com/user/emails", headers=headers)
        if emails_resp.status_code == 200:
            emails = emails_resp.json()
            if isinstance(emails, list):
                primary_verified = next(
                    (
                        e["email"]
                        for e in emails
                        if isinstance(e, dict)
                        and e.get("primary")
                        and e.get("verified") is True
                        and isinstance(e.get("email"), str)
                    ),
                    None,
                )
                any_verified = next(
                    (
                        e["email"]
                        for e in emails
                        if isinstance(e, dict)
                        and e.get("verified") is True
                        and isinstance(e.get("email"), str)
                    ),
                    None,
                )
                email = primary_verified or any_verified
    if not email:
        email = f"{gh_login}@users.noreply.github.com"

    email_lower = email.lower()
    now = datetime.now(UTC)
    db = request.app.state.db
    await _check_enforce_sso(db, email=email_lower)

    async with db.raw_session() as raw:
        user = await raw.scalar(select(User).where(User.github_login == gh_login))
        if user is None:
            by_email = await raw.scalar(select(User).where(User.email == email_lower))
            if by_email is not None:
                # Never auto-link a GitHub OAuth login onto an unverified password account (RH-02).
                if by_email.email_verified_at is None and by_email.password_hash is not None:
                    raise HTTPException(
                        409,
                        "An unverified password account already exists for this email. "
                        "Sign in with your password instead.",
                    )
                user = by_email
        if user is None:
            tid = uuid4()
            tenant = Tenant(
                id=tid,
                slug=_slugify(gh_login or "github"),
                mode=Mode.SELF_HOSTED if settings.self_hosted else Mode.CLOUD,
            )
            user = User(
                id=uuid4(),
                email=email_lower,
                name=profile.get("name") or gh_login or "GitHub User",
                github_login=gh_login,
                avatar_url=profile.get("avatar_url"),
                default_tenant_id=tid,
                email_verified_at=now,
            )
            is_new = True
        else:
            user.github_login = gh_login
            user.avatar_url = profile.get("avatar_url") or user.avatar_url
            if user.email_verified_at is None:
                user.email_verified_at = now
            tid = user.default_tenant_id
            is_new = False

    if not is_new:
        await _check_enforce_sso(db, email=email_lower, tenant_id=tid)
        if tid is None:
            raise HTTPException(403, "You are not a member of any active workspace")

    token, token_hash, expires_at = issue_session_token(tid)
    async with db.tenant_session(tid) as s:
        if is_new:
            s.add_all([tenant, user])
            await s.flush()
            s.add(TenantSlugRoute(slug=tenant.slug, tenant_id=tid))
            s.add(TenantMembership(tenant_id=tid, user_id=user.id, role="owner"))
            s.add(WorkspaceSettings(tenant_id=tid))
        else:
            membership = await s.scalar(
                select(TenantMembership).where(
                    TenantMembership.tenant_id == tid, TenantMembership.user_id == user.id
                )
            )
            if membership is None:
                raise HTTPException(403, "You are no longer a member of this workspace")
        s.add(
            UserSession(
                tenant_id=tid,
                user_id=user.id,
                token_hash=token_hash,
                expires_at=expires_at,
            )
        )

    redirect = RedirectResponse(_oauth_destination(parsed.get("next"), settings), status_code=302)
    _clear_oauth_state_cookie(redirect, settings)
    _set_session_cookie(redirect, token, settings)
    return redirect


class ForgotPasswordInput(Contract):
    email: str = Field(min_length=3, max_length=254)


class ForgotPasswordResponseDTO(Contract):
    status: str = "ok"
    message: str


class ResetPasswordInput(Contract):
    token: str = Field(min_length=10, max_length=256)
    new_password: str = Field(min_length=8, max_length=128)


class ResetPasswordResponseDTO(Contract):
    status: str = "password_reset"


def _send_reset_email_sync(settings, to_email: str, reset_url: str) -> None:
    msg = EmailMessage()
    msg["Subject"] = "Reset your RepoHive password"
    msg["From"] = settings.smtp_from
    msg["To"] = to_email
    msg.set_content(
        f"You requested a password reset for your RepoHive account.\n\n"
        f"Open this link within 30 minutes to choose a new password:\n{reset_url}\n\n"
        f"If you did not request this, you can safely ignore this email.\n"
    )
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as client:
        if settings.smtp_use_tls:
            client.starttls()
        if settings.smtp_username:
            client.login(settings.smtp_username, settings.smtp_password.get_secret_value())
        client.send_message(msg)


@router.post("/forgot-password", response_model=ForgotPasswordResponseDTO)
async def forgot_password(data: ForgotPasswordInput, request: Request):
    email = data.email.strip().lower()
    settings = request.app.state.settings
    request.app.state.rate_limiter.check(
        request,
        scope="auth:forgot-password",
        limit=settings.rate_limit_auth_per_minute,
        account_key=email,
    )
    db = request.app.state.db
    generic = ForgotPasswordResponseDTO(
        status="ok",
        message="If an account with that email exists, a password reset link has been sent.",
    )

    raw_token: str | None = None
    user_id: UUID | None = None
    async with db.raw_session() as raw:
        user = await raw.scalar(select(User).where(User.email == email))
        if user is not None and user.password_hash:
            raw_token = f"rst_{secrets.token_urlsafe(32)}"
            user_id = user.id
            raw.add(
                PasswordResetToken(
                    user_id=user.id,
                    token_hash=hash_session_token(raw_token),
                    expires_at=datetime.now(UTC) + timedelta(minutes=30),
                )
            )
            await raw.flush()

    if raw_token is not None and user_id is not None:
        reset_url = f"{settings.dashboard_url.rstrip('/')}/reset-password?token={raw_token}"
        if settings.smtp_host:
            try:
                await asyncio.to_thread(_send_reset_email_sync, settings, email, reset_url)
            except Exception:
                import structlog

                structlog.get_logger().warning(
                    "auth.password_reset.smtp_failed", user_id=str(user_id)
                )
        else:
            import structlog

            structlog.get_logger().info(
                "auth.password_reset.token_issued_no_smtp", user_id=str(user_id)
            )
    return generic


@router.post("/reset-password", response_model=ResetPasswordResponseDTO)
async def reset_password(data: ResetPasswordInput, request: Request):
    request.app.state.rate_limiter.check(
        request,
        scope="auth:reset-password",
        limit=request.app.state.settings.rate_limit_auth_per_minute,
    )
    db = request.app.state.db
    token_hash = hash_session_token(data.token.strip())
    now = datetime.now(UTC)

    async with db.raw_session() as raw:
        record = await raw.scalar(
            select(PasswordResetToken).where(PasswordResetToken.token_hash == token_hash)
        )
        if record is None or record.used_at is not None:
            raise HTTPException(400, "Password reset token is invalid or already used")
        exp = record.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=UTC)
        if exp <= now:
            raise HTTPException(400, "Password reset token has expired")

        user = await raw.get(User, record.user_id)
        if user is None:
            raise HTTPException(400, "Account not found")
        user.password_hash = hash_password(data.new_password)
        record.used_at = now
        # Revoke all existing sessions for this user across all workspaces.
        memberships = (
            await raw.scalars(
                select(TenantMembership.tenant_id).where(TenantMembership.user_id == user.id)
            )
        ).all()
        tenant_set = set(memberships)
        if user.default_tenant_id is not None:
            tenant_set.add(user.default_tenant_id)
        target_uid = user.id
        await raw.flush()

    for tid in tenant_set:
        async with db.tenant_session(tid) as ts:
            await ts.execute(
                delete(UserSession).where(
                    UserSession.tenant_id == tid,
                    UserSession.user_id == target_uid,
                )
            )

    return ResetPasswordResponseDTO(status="password_reset")


class VerifyEmailInput(Contract):
    token: str = Field(min_length=10, max_length=256)


class VerifyEmailResponseDTO(Contract):
    status: str = "verified"
    email: str


class ResendVerificationResponseDTO(Contract):
    status: str
    message: str


def _send_verification_email_sync(settings: ApiSettings, to_email: str, verify_url: str) -> None:
    msg = EmailMessage()
    msg["Subject"] = "Verify your RepoHive email address"
    msg["From"] = settings.smtp_from
    msg["To"] = to_email
    msg.set_content(
        f"Welcome to RepoHive!\n\n"
        f"Please verify your email address within 24 hours by opening this link:\n{verify_url}\n\n"
        f"If you did not create a RepoHive account, you can safely ignore this email.\n"
    )
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as client:
        if settings.smtp_use_tls:
            client.starttls()
        if settings.smtp_username:
            client.login(settings.smtp_username, settings.smtp_password.get_secret_value())
        client.send_message(msg)


async def _issue_and_send_verification(
    db, settings: ApiSettings, user_id: UUID, email: str
) -> bool:
    raw_token = f"evf_{secrets.token_urlsafe(32)}"
    async with db.raw_session() as raw:
        raw.add(
            EmailVerificationToken(
                user_id=user_id,
                token_hash=hash_session_token(raw_token),
                expires_at=datetime.now(UTC) + timedelta(hours=24),
            )
        )
        await raw.flush()

    verify_url = f"{settings.dashboard_url.rstrip('/')}/verify-email?token={raw_token}"
    if settings.smtp_host:
        try:
            await asyncio.to_thread(_send_verification_email_sync, settings, email, verify_url)
            return True
        except Exception:
            import structlog

            structlog.get_logger().warning(
                "auth.verify_email.smtp_failed", user_id=str(user_id)
            )
            return False
    import structlog

    structlog.get_logger().info(
        "auth.verify_email.token_issued_no_smtp", user_id=str(user_id)
    )
    return False


@router.post("/verify-email", response_model=VerifyEmailResponseDTO)
async def verify_email(data: VerifyEmailInput, request: Request):
    request.app.state.rate_limiter.check(
        request,
        scope="auth:verify-email",
        limit=request.app.state.settings.rate_limit_auth_per_minute,
    )
    db = request.app.state.db
    token_hash = hash_session_token(data.token.strip())
    now = datetime.now(UTC)

    async with db.raw_session() as raw:
        record = await raw.scalar(
            select(EmailVerificationToken).where(
                EmailVerificationToken.token_hash == token_hash
            )
        )
        if record is None or record.used_at is not None:
            raise HTTPException(400, "Verification link is invalid or already used")
        exp = record.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=UTC)
        if exp <= now:
            raise HTTPException(400, "Verification link has expired")
        user = await raw.get(User, record.user_id)
        if user is None:
            raise HTTPException(400, "Account not found")
        user.email_verified_at = now
        record.used_at = now
        verified_email = user.email
        await raw.flush()

    return VerifyEmailResponseDTO(status="verified", email=verified_email)


@router.post(
    "/resend-verification",
    response_model=ResendVerificationResponseDTO,
    dependencies=[Depends(authenticate)],
)
async def resend_verification(request: Request):
    settings = request.app.state.settings
    uid: UUID | None = getattr(request.state, "user_id", None)
    if uid is None:
        raise HTTPException(401, "Sign in with a user account to verify your email")
    db = request.app.state.db
    async with db.raw_session() as raw:
        user = await raw.get(User, uid)
        if user is None:
            raise HTTPException(404, "Account not found")
        if user.email_verified_at is not None:
            return ResendVerificationResponseDTO(
                status="already_verified",
                message="Your email address is already verified.",
            )
        email = user.email

    request.app.state.rate_limiter.check(
        request,
        scope="auth:resend-verification",
        limit=max(3, settings.rate_limit_auth_per_minute // 2),
        account_key=email,
    )
    sent = await _issue_and_send_verification(db, settings, uid, email)
    return ResendVerificationResponseDTO(
        status="sent",
        message=(
            f"Verification email sent to {email}."
            if sent
            else "Verification link generated (SMTP delivery is not configured on this server)."
        ),
    )
