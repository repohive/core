from __future__ import annotations

import base64
import json
import re
import time
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

import httpx
import litellm
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from jwt.exceptions import InvalidKeyError
from pydantic import Field
from repohive_contracts import (
    AgentName,
    ContactResponseDTO,
    DeployBotsResponseDTO,
    GeneratedFileDTO,
    ProviderStatusDTO,
    RepoEnvironment,
    RepoPolicy,
    RepositoryDTO,
    SetupStatusDTO,
    StackDetectionDTO,
    WorkspaceSettingsDTO,
)
from repohive_contracts.config import AgentPolicy, AutoMergeRules, Triggers, Verification
from repohive_contracts.core import Contract
from repohive_db import ContactSubmission, GithubInstallation, Repository, User, WorkspaceSettings
from repohive_db.github_app import github_app_credentials
from repohive_llm import check_model_capabilities, validate_model_id
from sqlalchemy import select

from .auth import compute_setup_status, exchange_github_code
from .github_installations import (
    GITHUB_API,
    app_headers,
    link_installation,
    sync_repositories,
    user_has_installation,
)
from .repo_activation import (
    check_activation,
    locked_repository_grant,
    locked_workspace,
    require_repo_manager,
    require_repo_manager_user,
)
from .repo_health import (
    STACK_PRESETS,
    check_repo_activation_health,
    detect_repo_stack,
    gated_agents_for_entitlements,
    repo_to_dto,
    resolve_tenant_entitlements,
)
from .runtime import (
    Session,
    lookup,
    require_maintainer,
    require_owner,
    resolve_user_session,
    scoped,
    workspace_access,
)
from .security import (
    SESSION_COOKIE_NAME,
    decrypt_secret,
    encrypt_secret,
    mask_secret,
    sign_state,
    verify_state,
)

router = APIRouter(prefix="/api/v1", dependencies=[Depends(workspace_access)], tags=["setup"])
public = APIRouter(prefix="/api/v1/public", tags=["public"])
callback_router = APIRouter(prefix="/api/v1", tags=["setup"])

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

SKILL_TEMPLATES: dict[str, str] = {
    "triage": "# Triage Agent\n\nClassify incoming issues, identify root cause area, and suggest concrete next labels or /fix commands without making code edits.\n",
    "fix": "# Fix Agent\n\nReproduce the reported bug, apply the minimal scoped patch, run all verify commands from .agents/policy.json, and summarize evidence.\n",
    "review": "# Review Agent\n\nAudit pull request diffs for correctness, security regressions, missing tests, and policy compliance before approving or requesting changes.\n",
    "rebase": "# Rebase Agent\n\nRebase out-of-date pull requests cleanly onto the base branch and verify all required checks pass.\n",
    "bump_deps": "# Dependency Bump Agent\n\nUpdate outdated dependencies in small isolated pull requests and verify lockfiles and tests pass cleanly.\n",
    "plan": "# Plan Agent\n\nBreak large feature issues into ordered, file-scoped tasks with explicit dependencies for maintainer approval.\n",
    "build": "# Build Agent\n\nImplement approved plan tasks sequentially, strictly adhering to declared file scopes and verification checks.\n",
}


async def _get_or_create_settings(s, tid: UUID) -> WorkspaceSettings:
    ws = await s.get(WorkspaceSettings, tid)
    if ws is None:
        ws = WorkspaceSettings(tenant_id=tid)
        s.add(ws)
        await s.flush()
    return ws


def _detect_model_provider(model: str | None) -> str | None:
    if not model:
        return None
    low = model.strip().lower()
    if "/" in low:
        prefix = low.split("/", 1)[0]
        if prefix in {"openai", "anthropic", "openrouter"}:
            return prefix
    if low.startswith(("gpt-", "o1", "o3", "o4")):
        return "openai"
    if low.startswith("claude"):
        return "anthropic"
    return None


def _is_small_model(model: str | None) -> tuple[bool, str | None]:
    if not model:
        return False, None
    low = model.strip().lower()
    if any(tok in low for tok in ("mini", "nano", "haiku", "flash-lite", "small", "7b", "8b")):
        return (
            True,
            f"{model} is a small/fast model and may struggle with multi-file fixes or plans. "
            "Consider openai/gpt-4.1, openai/gpt-4o, or anthropic/claude-sonnet-4-5 for code edits.",
        )
    return False, None


def _build_provider_statuses(
    ws: WorkspaceSettings, decrypted: dict[str, str | None]
) -> list[ProviderStatusDTO]:
    meta = dict(getattr(ws, "llm_provider_meta_json", None) or {})
    statuses: list[ProviderStatusDTO] = []
    for prov in ("openai", "anthropic", "openrouter"):
        raw = decrypted.get(prov)
        pmeta = meta.get(prov) if isinstance(meta.get(prov), dict) else {}
        configured = bool(raw)
        last4 = (raw[-4:] if raw and len(raw) >= 4 else pmeta.get("last4")) if configured else None
        verified_at = pmeta.get("verified_at")
        last_error = pmeta.get("last_error")
        if not configured:
            st: Literal["not_set", "saved", "verified", "failed"] = "not_set"
        elif last_error:
            st = "failed"
        elif verified_at:
            st = "verified"
        else:
            st = "saved"
        statuses.append(
            ProviderStatusDTO(
                provider=prov,  # type: ignore[arg-type]
                configured=configured,
                last4=last4,
                key_hint=(f"••••{last4}" if last4 else mask_secret(raw)),
                status=st,
                verified_at=verified_at,
                last_error=last_error,
            )
        )
    return statuses


def _to_settings_dto(ws: WorkspaceSettings, secret_key: str) -> WorkspaceSettingsDTO:
    tid = ws.tenant_id
    gh_pem = decrypt_secret(secret_key, tid, "github_private_key", ws.github_private_key_enc)
    gh_wh = decrypt_secret(secret_key, tid, "github_webhook_secret", ws.github_webhook_secret_enc)
    openai = decrypt_secret(secret_key, tid, "openai_api_key", ws.openai_api_key_enc)
    anthropic = decrypt_secret(secret_key, tid, "anthropic_api_key", ws.anthropic_api_key_enc)
    openrouter = decrypt_secret(secret_key, tid, "openrouter_api_key", ws.openrouter_api_key_enc)
    return WorkspaceSettingsDTO(
        tenant_id=tid,
        github_app_id=ws.github_app_id,
        github_app_slug=ws.github_app_slug,
        github_private_key_configured=bool(gh_pem),
        github_private_key_hint=mask_secret(gh_pem, is_pem=True),
        github_webhook_secret_configured=bool(gh_wh),
        github_webhook_secret_hint=mask_secret(gh_wh),
        llm_mode="byok",
        default_model=ws.default_model,
        fallback_models=list(ws.fallback_models_json or []),
        openai_configured=bool(openai),
        openai_key_hint=mask_secret(openai),
        anthropic_configured=bool(anthropic),
        anthropic_key_hint=mask_secret(anthropic),
        openrouter_configured=bool(openrouter),
        openrouter_key_hint=mask_secret(openrouter),
        providers=_build_provider_statuses(ws, {"openai": openai, "anthropic": anthropic, "openrouter": openrouter}),
        default_model_provider=_detect_model_provider(ws.default_model),
        default_model_is_small=_is_small_model(ws.default_model)[0],
        default_model_warning=_is_small_model(ws.default_model)[1],
        run_token_budget=getattr(ws, "run_token_budget", None),
        sandbox_driver=ws.sandbox_driver,
        max_concurrency=ws.max_concurrency,
        self_dogfood_repo=ws.self_dogfood_repo,
        global_kill_switch=ws.global_kill_switch,
        kill_switch_reason=ws.kill_switch_reason,
        killed_at=ws.killed_at,
        default_require_approval=ws.default_require_approval,
        updated_at=ws.updated_at,
    )


@router.get("/setup/status", response_model=SetupStatusDTO)
async def setup_status(request: Request, s: Session):
    return await compute_setup_status(s, request.app.state.settings)


async def _installation_ownership_error(
    request: Request, installation_id: int, account: dict, code: str | None
) -> str | None:
    settings = request.app.state.settings
    if code is not None:
        client = request.app.state.github_http
        client_id = settings.github_app_client_id
        secret = settings.github_app_client_secret.get_secret_value()
        if not client_id and not secret:
            client_id = settings.github_oauth_client_id
            secret = settings.github_oauth_client_secret.get_secret_value()
        if not client_id or not secret:
            return "install_oauth_unconfigured"
        callback_url = f"{settings.api_public_url.rstrip('/')}/api/v1/github/install/callback"
        token = await exchange_github_code(client, client_id, secret, code, callback_url)
        if not token:
            return "install_oauth_failed"
        if not await user_has_installation(client, token, installation_id):
            return "installation_access_denied"
        return None

    if account["type"] != "User":
        return "install_oauth_required"
    async with request.app.state.db.tenant_session(request.state.tenant_id) as s:
        login = await s.scalar(select(User.github_login).where(User.id == request.state.user_id))
    if not login:
        return "github_login_required"
    if login.lower() != account["login"].lower():
        return "installation_access_denied"
    return None


@callback_router.get("/github/install/callback", response_class=RedirectResponse, status_code=302)
async def github_install_callback(
    request: Request,
    installation_id: int,
    setup_action: str = "install",
    state: str | None = None,
    code: str | None = None,
):
    settings = request.app.state.settings
    target = f"{settings.dashboard_url.rstrip('/')}/dashboard/setup"

    def reject(reason: str) -> RedirectResponse:
        return RedirectResponse(f"{target}?github_error={reason}", status_code=302)

    if setup_action == "request":
        return reject("pending_approval")
    cookie = request.cookies.get(SESSION_COOKIE_NAME)
    if not cookie or not await resolve_user_session(request, cookie):
        return reject("missing_session")
    tid = request.state.tenant_id
    payload = verify_state(settings.repohive_secret_key.get_secret_value(), state or "")
    if payload and payload.get("kind") == "github_install" and payload.get("tenant_id") != str(tid):
        return reject("workspace_mismatch")

    # Finish the scoped manager check before reading provider metadata or
    # exchanging any authorization code. The writer repeats it under lock.
    async with request.app.state.db.tenant_session(tid) as s:
        try:
            await require_repo_manager(request, s)
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            return reject("repo_manage_required")

    client = request.app.state.github_http
    try:
        headers = app_headers(github_app_credentials(settings))
        resp = await client.get(
            f"{GITHUB_API}/app/installations/{installation_id}", headers=headers
        )
        resp.raise_for_status()
        metadata = resp.json()
        error = await _installation_ownership_error(
            request, installation_id, metadata["account"], code
        )
        if error:
            return reject(error)
        async with request.app.state.db.tenant_session(tid) as s:
            await locked_workspace(s)
            try:
                await require_repo_manager(request, s, final=True)
            except HTTPException as exc:
                if exc.status_code != 403:
                    raise
                return reject("repo_manage_required")
            install = await link_installation(
                s, installation_id, metadata["account"]["login"], metadata["permissions"]
            )
            if install is None:
                return reject("installation_in_use")
            count = await sync_repositories(s, client, headers, install)
    except (httpx.HTTPError, InvalidKeyError, ValueError, KeyError, TypeError):
        return reject("github_api")
    return RedirectResponse(f"{target}?github_installed=1&repos={count}", status_code=302)


class GitHubSyncResult(Contract):
    installations: int
    synced_repos: int


@router.post("/setup/github-sync", response_model=GitHubSyncResult)
async def github_sync(request: Request, s: Session):
    await require_repo_manager(request, s)
    await locked_workspace(s)
    await require_repo_manager(request, s, final=True)
    installs = (
        await s.scalars(
            scoped(s, GithubInstallation)
            .where(GithubInstallation.suspended_at.is_(None))
            .order_by(GithubInstallation.github_id)
            .with_for_update()
        )
    ).all()
    settings = request.app.state.settings
    ws = await s.get(WorkspaceSettings, s.info["tenant_id"])
    app = github_app_credentials(settings, ws)
    count = 0
    try:
        for install in installs:
            count += await sync_repositories(
                s, request.app.state.github_http, app_headers(app), install
            )
    except (httpx.HTTPError, InvalidKeyError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(502, "GitHub repository sync failed") from exc
    return GitHubSyncResult(installations=len(installs), synced_repos=count)


class GitHubManifestRequest(Contract):
    app_name: str = Field(default="RepoHive Bot", min_length=2, max_length=34)
    public_url: str | None = None
    is_public: bool = False


class GitHubManifestResponse(Contract):
    action_url: str
    state: str
    manifest: dict[str, Any]
    manifest_json: str


@router.post("/setup/github-manifest", response_model=GitHubManifestResponse, dependencies=[require_owner])
async def build_github_manifest(request: Request, s: Session, data: GitHubManifestRequest):
    await require_repo_manager(request, s)
    settings = request.app.state.settings
    tid = s.info["tenant_id"]
    base_api = (data.public_url or settings.api_public_url).rstrip("/")
    state = sign_state(
        settings.repohive_secret_key.get_secret_value(),
        {
            "tenant_id": str(tid),
            "kind": "github_manifest",
            "issuer": (
                {"kind": "user", "id": str(request.state.user_id)}
                if request.state.user_id is not None
                else {"kind": "trusted_default"}
            ),
        },
    )
    manifest = {
        "name": data.app_name,
        "url": settings.dashboard_url.rstrip("/"),
        "hook_attributes": {"url": f"{base_api}/webhooks/github", "active": True},
        "redirect_url": f"{base_api}/api/v1/setup/github-manifest/callback?state={state}",
        "public": data.is_public,
        "default_permissions": {
            "contents": "write",
            "issues": "write",
            "pull_requests": "write",
            "checks": "read",
            "metadata": "read",
            "statuses": "read",
        },
        "default_events": [
            "issues",
            "issue_comment",
            "pull_request",
            "pull_request_review",
            "check_suite",
            "installation",
            "installation_repositories",
        ],
    }
    return GitHubManifestResponse(
        action_url="https://github.com/settings/apps/new",
        state=state,
        manifest=manifest,
        manifest_json=json.dumps(manifest),
    )


def _manifest_issuer(parsed: dict, default_tenant: UUID) -> tuple[UUID, UUID | None]:
    # Existing state signing/MAC and expiry stay unchanged. Old unconsumed
    # handoffs without an attributable issuer require a fresh setup.
    try:
        tid = UUID(parsed["tenant_id"])
        issuer = parsed["issuer"]
        if issuer == {"kind": "trusted_default"} and tid == default_tenant:
            return tid, None
        if isinstance(issuer, dict) and set(issuer) == {"kind", "id"} and issuer["kind"] == "user":
            return tid, UUID(issuer["id"])
    except (ValueError, AttributeError, KeyError, TypeError):
        pass
    raise HTTPException(400, "Restart GitHub App setup to verify the issuing workspace manager")


@callback_router.get("/setup/github-manifest/callback")
async def github_manifest_callback(
    request: Request, code: str = Query(...), state: str = Query(...)
):
    settings = request.app.state.settings
    secret = settings.repohive_secret_key.get_secret_value()
    parsed = verify_state(secret, state)
    if parsed is None or parsed.get("kind") != "github_manifest":
        raise HTTPException(400, "Invalid or expired manifest state")
    tid, issuer = _manifest_issuer(parsed, settings.default_tenant_id)
    if issuer is not None:
        async with request.app.state.db.tenant_session(tid) as s:
            await require_repo_manager_user(s, issuer)

    client: httpx.AsyncClient = request.app.state.github_http
    resp = await client.post(
        f"https://api.github.com/app-manifests/{code}/conversions",
        headers={"Accept": "application/vnd.github+json"},
    )
    resp.raise_for_status()
    payload = resp.json()

    app_id = str(payload["id"])
    slug = payload.get("slug") or "repohive"
    pem = payload.get("pem", "")
    webhook_secret = payload.get("webhook_secret", "")

    async with request.app.state.db.tenant_session(tid) as s:
        await locked_workspace(s)
        if issuer is not None:
            await require_repo_manager_user(s, issuer, final=True)
        ws = await _get_or_create_settings(s, tid)
        ws.github_app_id = app_id
        ws.github_app_slug = slug
        if pem:
            ws.github_private_key_enc = encrypt_secret(secret, tid, "github_private_key", pem)
        if webhook_secret:
            ws.github_webhook_secret_enc = encrypt_secret(
                secret, tid, "github_webhook_secret", webhook_secret
            )

    target = f"{settings.dashboard_url.rstrip('/')}/dashboard/setup?github=connected&slug={slug}"
    return RedirectResponse(target, status_code=302)


@router.get("/settings", response_model=WorkspaceSettingsDTO)
async def get_settings(request: Request, s: Session):
    ws = await _get_or_create_settings(s, s.info["tenant_id"])
    secret = request.app.state.settings.repohive_secret_key.get_secret_value()
    return _to_settings_dto(ws, secret)


class GitHubSettingsInput(Contract):
    github_app_id: str | None = None
    github_app_slug: str | None = None
    github_private_key_pem: str | None = None
    github_webhook_secret: str | None = None


@router.put("/settings/github", response_model=WorkspaceSettingsDTO, dependencies=[require_owner])
async def update_github_settings(request: Request, s: Session, data: GitHubSettingsInput):
    await require_repo_manager(request, s)
    await locked_workspace(s)
    await require_repo_manager(request, s, final=True)
    tid = s.info["tenant_id"]
    ws = await _get_or_create_settings(s, tid)
    secret = request.app.state.settings.repohive_secret_key.get_secret_value()
    if data.github_app_id is not None:
        ws.github_app_id = data.github_app_id.strip() or None
    if data.github_app_slug is not None:
        ws.github_app_slug = data.github_app_slug.strip() or None
    if data.github_private_key_pem:
        ws.github_private_key_enc = encrypt_secret(
            secret, tid, "github_private_key", data.github_private_key_pem.strip()
        )
    if data.github_webhook_secret:
        ws.github_webhook_secret_enc = encrypt_secret(
            secret, tid, "github_webhook_secret", data.github_webhook_secret.strip()
        )
    ws.updated_at = datetime.now(UTC)
    ws.updated_at = datetime.now(UTC)
    await s.flush()
    return _to_settings_dto(ws, secret)


class LlmSettingsInput(Contract):
    # Accepted for backwards compatibility with older consoles; RepoHive is BYOK-only.
    llm_mode: str = "byok"
    default_model: str | None = Field(default=None, min_length=2, max_length=120)
    fallback_models: list[str] | None = None
    openai_api_key: str | None = None
    anthropic_api_key: str | None = None
    openrouter_api_key: str | None = None
    clear_openai_api_key: bool = False
    clear_anthropic_api_key: bool = False
    clear_openrouter_api_key: bool = False
    run_token_budget: int | None = Field(default=None, ge=16000, le=1000000)


@router.put("/settings/llm", response_model=WorkspaceSettingsDTO, dependencies=[require_owner])
async def update_llm_settings(request: Request, s: Session, data: LlmSettingsInput):
    tid = s.info["tenant_id"]
    ws = await _get_or_create_settings(s, tid)
    secret = request.app.state.settings.repohive_secret_key.get_secret_value()
    ws.llm_mode = "byok"
    if "default_model" in data.model_fields_set and data.default_model is not None:
        cleaned_default = data.default_model.strip()
        ok_model, model_err = validate_model_id(cleaned_default)
        if not ok_model:
            raise HTTPException(422, model_err)
        ws.default_model = cleaned_default
    if "fallback_models" in data.model_fields_set and data.fallback_models is not None:
        cleaned_fallbacks: list[str] = []
        for raw_m in data.fallback_models:
            m = raw_m.strip()
            if not m:
                continue
            ok_fb, fb_err = validate_model_id(m)
            if not ok_fb:
                raise HTTPException(422, fb_err)
            if m not in cleaned_fallbacks:
                cleaned_fallbacks.append(m)
        ws.fallback_models_json = cleaned_fallbacks
    if "run_token_budget" in data.model_fields_set:
        ws.run_token_budget = data.run_token_budget
    meta = dict(ws.llm_provider_meta_json or {})
    if data.clear_openai_api_key:
        ws.openai_api_key_enc = None
        meta.pop("openai", None)
    elif data.openai_api_key:
        cleaned = data.openai_api_key.strip()
        ws.openai_api_key_enc = encrypt_secret(secret, tid, "openai_api_key", cleaned)
        meta["openai"] = {"last4": cleaned[-4:], "verified_at": None, "last_error": None}
    if data.clear_anthropic_api_key:
        ws.anthropic_api_key_enc = None
        meta.pop("anthropic", None)
    elif data.anthropic_api_key:
        cleaned = data.anthropic_api_key.strip()
        ws.anthropic_api_key_enc = encrypt_secret(secret, tid, "anthropic_api_key", cleaned)
        meta["anthropic"] = {"last4": cleaned[-4:], "verified_at": None, "last_error": None}
    if data.clear_openrouter_api_key:
        ws.openrouter_api_key_enc = None
        meta.pop("openrouter", None)
    elif data.openrouter_api_key:
        cleaned = data.openrouter_api_key.strip()
        ws.openrouter_api_key_enc = encrypt_secret(secret, tid, "openrouter_api_key", cleaned)
        meta["openrouter"] = {"last4": cleaned[-4:], "verified_at": None, "last_error": None}
    ws.llm_provider_meta_json = meta
    ws.updated_at = datetime.now(UTC)
    await s.flush()
    return _to_settings_dto(ws, secret)


@router.delete(
    "/settings/llm/{provider}",
    response_model=WorkspaceSettingsDTO,
    dependencies=[require_owner],
)
async def delete_llm_provider_key(
    provider: Literal["openai", "anthropic", "openrouter"],
    request: Request,
    s: Session,
):
    tid = s.info["tenant_id"]
    ws = await _get_or_create_settings(s, tid)
    secret = request.app.state.settings.repohive_secret_key.get_secret_value()
    if provider == "openai":
        ws.openai_api_key_enc = None
    elif provider == "anthropic":
        ws.anthropic_api_key_enc = None
    else:
        ws.openrouter_api_key_enc = None
    meta = dict(ws.llm_provider_meta_json or {})
    meta.pop(provider, None)
    ws.llm_provider_meta_json = meta
    ws.updated_at = datetime.now(UTC)
    await s.flush()
    return _to_settings_dto(ws, secret)


class RuntimeSettingsInput(Contract):
    sandbox_driver: Literal["docker", "ecs", "e2b", "local"] = "docker"
    max_concurrency: int = Field(default=4, ge=1, le=64)


@router.put("/settings/runtime", response_model=WorkspaceSettingsDTO, dependencies=[require_owner])
async def update_runtime_settings(request: Request, s: Session, data: RuntimeSettingsInput):
    tid = s.info["tenant_id"]
    ws = await _get_or_create_settings(s, tid)
    ws.sandbox_driver = data.sandbox_driver
    ws.max_concurrency = data.max_concurrency
    ws.updated_at = datetime.now(UTC)
    await s.flush()
    secret = request.app.state.settings.repohive_secret_key.get_secret_value()
    return _to_settings_dto(ws, secret)


class LlmTestRequest(Contract):
    provider: Literal["openai", "anthropic", "openrouter"] = "openai"
    model: str | None = None


class LlmTestResponse(Contract):
    ok: bool
    provider: str
    model: str
    latency_ms: int
    message: str
    verified_at: datetime | None = None
    error: str | None = None
    supports_tools: bool | None = None


def _default_probe_model(provider: str, workspace_model: str) -> str:
    if workspace_model and workspace_model.lower().startswith(f"{provider}/"):
        return workspace_model
    return {
        "openai": "openai/gpt-4.1",
        "anthropic": "anthropic/claude-sonnet-4-5",
        "openrouter": "openrouter/openai/gpt-4o-mini",
    }[provider]


def _sanitize_provider_error(exc: Exception, key: str) -> str:
    msg = str(exc) or type(exc).__name__
    if key and key in msg:
        msg = msg.replace(key, "[REDACTED]")
    return msg[:300]


@router.post("/settings/llm/test", response_model=LlmTestResponse, dependencies=[require_owner])
async def test_llm_settings(request: Request, s: Session, data: LlmTestRequest):
    t0 = time.perf_counter()
    tid = s.info["tenant_id"]
    ws = await _get_or_create_settings(s, tid)
    secret = request.app.state.settings.repohive_secret_key.get_secret_value()
    model = (data.model or _default_probe_model(data.provider, ws.default_model)).strip()

    ok_model, model_err = validate_model_id(model)
    if not ok_model:
        ms = max(1, int((time.perf_counter() - t0) * 1000))
        return LlmTestResponse(
            ok=False,
            provider=data.provider,
            model=model,
            latency_ms=ms,
            message=model_err,
            error=model_err,
        )

    enc_map = {
        "openai": ("openai_api_key", ws.openai_api_key_enc),
        "anthropic": ("anthropic_api_key", ws.anthropic_api_key_enc),
        "openrouter": ("openrouter_api_key", ws.openrouter_api_key_enc),
    }
    field, enc = enc_map[data.provider]
    key = decrypt_secret(secret, tid, field, enc)
    meta = dict(ws.llm_provider_meta_json or {})
    if not key:
        ms = max(1, int((time.perf_counter() - t0) * 1000))
        err = f"No {data.provider} API key saved yet. Save a key first to verify."
        return LlmTestResponse(
            ok=False,
            provider=data.provider,
            model=model,
            latency_ms=ms,
            message=err,
            error=err,
        )
    if len(key) < 12:
        ms = max(1, int((time.perf_counter() - t0) * 1000))
        err = f"Saved {data.provider} key looks too short."
        meta[data.provider] = {
            **(meta.get(data.provider) or {}),
            "last4": key[-4:],
            "verified_at": None,
            "last_error": err,
        }
        ws.llm_provider_meta_json = meta
        await s.flush()
        return LlmTestResponse(
            ok=False,
            provider=data.provider,
            model=model,
            latency_ms=ms,
            message=err,
            error=err,
        )

    caps = check_model_capabilities(model)
    completion_fn = getattr(request.app.state, "llm_test_completion", None) or litellm.acompletion
    try:
        await completion_fn(
            model=model,
            messages=[{"role": "user", "content": "Reply with OK."}],
            max_tokens=8,
            api_key=key,
            num_retries=0,
            timeout=15,
        )
    except Exception as exc:
        ms = max(1, int((time.perf_counter() - t0) * 1000))
        err = f"{data.provider} check failed for {model}: {_sanitize_provider_error(exc, key)}"
        meta[data.provider] = {
            **(meta.get(data.provider) or {}),
            "last4": key[-4:],
            "verified_at": None,
            "last_error": err,
        }
        ws.llm_provider_meta_json = meta
        await s.flush()
        return LlmTestResponse(
            ok=False,
            provider=data.provider,
            model=model,
            latency_ms=ms,
            message=err,
            error=err,
            supports_tools=caps.supports_tools,
        )

    ms = max(1, int((time.perf_counter() - t0) * 1000))
    now = datetime.now(UTC)
    meta[data.provider] = {
        **(meta.get(data.provider) or {}),
        "last4": key[-4:],
        "verified_at": now.isoformat(),
        "last_error": None,
    }
    ws.llm_provider_meta_json = meta
    await s.flush()
    tool_note = (
        "Tool calling supported."
        if caps.supports_tools
        else "Warning: model does not advertise tool-calling support."
    )
    return LlmTestResponse(
        ok=True,
        provider=data.provider,
        model=model,
        latency_ms=ms,
        message=f"Verified {data.provider} key with live call to {model} ({ms} ms). {tool_note}",
        verified_at=now,
        supports_tools=caps.supports_tools,
    )


class DeployBotsRequest(Contract):
    agents: list[AgentName] = Field(
        default_factory=lambda: [
            "triage",
            "fix",
            "review",
            "rebase",
            "bump_deps",
            "plan",
            "build",
        ]
    )
    stack_preset: Literal[
        "python-uv", "node-npm", "node-pnpm", "node-yarn", "node-bun", "go", "rust", "custom"
    ] = "python-uv"
    verify_commands: list[str] = Field(default_factory=list)
    setup_command: str | None = None
    verify_setup: str | None = None
    base_image: str | None = None
    setup_commands: list[str] | None = None
    network_allowlist: list[str] | None = None
    environment_json: dict[str, Any] | None = None
    policy_json: dict[str, Any] | None = None
    allow_paths: list[str] = Field(default_factory=lambda: ["**"])
    deny_paths: list[str] = Field(
        default_factory=lambda: [".github/workflows/**", ".agents/**"]
    )
    auto_merge_enabled: bool = False
    auto_merge_paths: list[str] = Field(default_factory=lambda: ["docs/**", "tests/**"])
    self_dogfood: bool = False
    dry_run: bool = True


@router.post("/repos/{repo_id}/deploy-bots", response_model=DeployBotsResponseDTO, dependencies=[require_maintainer])
async def deploy_bots(
    request: Request, repo_id: UUID, data: DeployBotsRequest, s: Session
):
    repo = await lookup(s, Repository, repo_id)
    tid = s.info["tenant_id"]
    preset = STACK_PRESETS[data.stack_preset]
    verify_cmds = data.verify_commands or list(preset["verify_commands"])
    env_setup_cmds = (
        list(data.setup_commands)
        if data.setup_commands is not None
        else list(preset["setup_commands"])
    )
    if "verify_setup" in data.model_fields_set:
        setup_cmd = data.verify_setup
    elif "setup_command" in data.model_fields_set:
        setup_cmd = data.setup_command
    elif data.setup_commands is not None:
        setup_cmd = " && ".join(env_setup_cmds) if env_setup_cmds else None
    elif env_setup_cmds:
        setup_cmd = " && ".join(env_setup_cmds)
    else:
        setup_cmd = None

    entitlements = await resolve_tenant_entitlements(s, request.app.state.settings)
    gated = gated_agents_for_entitlements(entitlements)
    gated_requested = sorted(a for a in data.agents if a in gated)
    effective_agents = [a for a in data.agents if a not in gated]

    auto_merge: AutoMergeRules | Literal[False] = False
    if data.auto_merge_enabled and data.auto_merge_paths:
        auto_merge = AutoMergeRules(
            authors="maintainers",
            paths=data.auto_merge_paths,
            require_checks=[],
        )

    agents_cfg: dict[AgentName, AgentPolicy] = {}
    for agent_name in data.agents:
        agents_cfg[agent_name] = AgentPolicy(
            enabled=(agent_name in effective_agents),
            allow=list(data.allow_paths),
            deny=list(data.deny_paths),
            auto_merge=auto_merge if agent_name in {"review", "rebase"} else False,
            require_write_approval=(agent_name == "build"),
        )

    commands_map: dict[str, AgentName] = {}
    labels_map: dict[str, AgentName] = {}
    for a in effective_agents:
        cmd_key = "/" + a.replace("_", "-")
        commands_map[cmd_key] = a
        labels_map[f"repohive:{a}"] = a

    if data.policy_json is not None:
        policy = RepoPolicy.model_validate(data.policy_json)
        for g_ag in gated:
            if g_ag in policy.agents:
                policy.agents[g_ag].enabled = False
    else:
        policy = RepoPolicy(
            version=1,
            verify=Verification(setup=setup_cmd, commands=verify_cmds, timeout_sec=900),
            triggers=Triggers(commands=commands_map, labels=labels_map),
            agents=agents_cfg,
        )

    if data.environment_json is not None:
        environment = RepoEnvironment.model_validate(data.environment_json)
    else:
        environment = RepoEnvironment(
            base_image=data.base_image or preset["base_image"],
            setup_commands=env_setup_cmds,
            env_allowlist=[],
            network_allowlist=(
                list(data.network_allowlist)
                if data.network_allowlist is not None
                else list(preset["network_allowlist"])
            ),
            timeout_seconds=900,
        )

    policy_dict = policy.model_dump(mode="json", by_alias=True)
    env_dict = environment.model_dump(mode="json", by_alias=True)

    files: list[GeneratedFileDTO] = [
        GeneratedFileDTO(
            path=".agents/policy.json",
            content=json.dumps(policy_dict, indent=2) + "\n",
        ),
        GeneratedFileDTO(
            path=".agents/environment.json",
            content=json.dumps(env_dict, indent=2) + "\n",
        ),
    ]
    for a in effective_agents:
        files.append(
            GeneratedFileDTO(
                path=f".agents/skills/{a}.md",
                content=SKILL_TEMPLATES.get(a, f"# {a} Agent\n"),
            )
        )

    branch = "repohive/setup-agents"
    if data.dry_run:
        return DeployBotsResponseDTO(
            repo_id=repo.id,
            full_name=repo.full_name,
            dry_run=True,
            status="preview",
            pr_url=None,
            branch=branch,
            self_dogfood=data.self_dogfood,
            policy=policy_dict,
            environment=env_dict,
            files=files,
            gated_agents=gated_requested,
            message=f"Preview generated for {len(files)} files in {repo.full_name}.",
        )

    await require_repo_manager(request, s)
    tenant = await locked_workspace(s)
    await require_repo_manager(request, s, final=True)
    repo, inst = await locked_repository_grant(s, repo_id)
    await check_activation(request, s, tenant, repo, inst)
    repo.enabled = True
    ws = await _get_or_create_settings(s, tid)
    if data.self_dogfood:
        ws.self_dogfood_repo = repo.full_name
    await s.flush()

    pr_url: str | None = None
    status = "configured_locally"
    message = (
        f"Repository {repo.full_name} was activated in RepoHive; the GitHub setup PR was not confirmed. "
        "GitHub may have retained partial setup changes. Review the repository before retrying."
    )

    if inst is not None:
        try:
            access = request.app.state.access(inst, repo)
            branch_info = await access.get(f"/branches/{repo.default_branch}", contents="read")
            base_sha = branch_info["commit"]["sha"]
            headers = await access.headers(contents="write", pull_requests="write")
            ref_resp = await access.client.post(
                f"{access.prefix}/git/refs",
                headers=headers,
                json={"ref": f"refs/heads/{branch}", "sha": base_sha},
            )
            if ref_resp.status_code != 201:
                raise ValueError("GitHub setup ref creation was not confirmed")
            created_ref = ref_resp.json()
            if not isinstance(created_ref, dict) or created_ref.get("ref") != f"refs/heads/{branch}":
                raise ValueError("Unexpected GitHub setup ref")
            ref_target = created_ref.get("object")
            if (not isinstance(ref_target, dict) or ref_target.get("type") != "commit"
                    or ref_target.get("sha") != base_sha):
                raise ValueError("Unexpected GitHub setup ref target")
            for f in files:
                encoded = base64.b64encode(f.content.encode("utf-8")).decode("ascii")
                put_resp = await access.client.put(
                    f"{access.prefix}/contents/{f.path}",
                    headers=headers,
                    json={
                        "message": f"chore(repohive): add {f.path}",
                        "content": encoded,
                        "branch": branch,
                    },
                )
                if put_resp.status_code not in (200, 201):
                    raise ValueError("GitHub setup file write was not confirmed")
            pr_resp = await access.client.post(
                f"{access.prefix}/pulls",
                headers=headers,
                json={
                    "title": "chore(repohive): activate autonomous maintenance agents",
                    "head": branch,
                    "base": repo.default_branch,
                    "body": (
                        "Generated by RepoHive Guided Setup.\n\n"
                        f"- Enabled agents: {', '.join(a for a in data.agents)}\n"
                        f"- Stack preset: {data.stack_preset}\n"
                        f"- Self-dogfooding: {'enabled' if data.self_dogfood else 'disabled'}\n"
                    ),
                },
            )
            if pr_resp.status_code != 201:
                raise ValueError("GitHub setup PR creation was not confirmed")
            pr_data = pr_resp.json()
            candidate_url = pr_data.get("html_url") if isinstance(pr_data, dict) else None
            uri = re.fullmatch(
                r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)",
                candidate_url if isinstance(candidate_url, str) else "",
            )
            if (uri is None or uri[1].casefold() != repo.full_name.casefold()
                    or ("number" in pr_data and (
                        type(pr_data["number"]) is not int or str(pr_data["number"]) != uri[2]
                    ))):
                raise ValueError("Unexpected GitHub setup PR URL")
            pr_url = candidate_url
            status = "pr_opened"
            message = f"Opened a setup PR on {repo.full_name}. RepoHive enabled the repository; the setup PR still needs review and merge."
        except (httpx.HTTPError, ValueError, KeyError, RuntimeError):
            pass

    return DeployBotsResponseDTO(
        repo_id=repo.id,
        full_name=repo.full_name,
        dry_run=False,
        status=status,
        pr_url=pr_url,
        branch=branch,
        self_dogfood=data.self_dogfood,
        policy=policy_dict,
        environment=env_dict,
        files=files,
        message=message,
    )


class ContactInput(Contract):
    name: str = Field(min_length=2, max_length=120)
    email: str = Field(min_length=5, max_length=255)
    company: str | None = Field(default=None, max_length=160)
    topic: str = Field(default="general", min_length=2, max_length=80)
    message: str = Field(min_length=10, max_length=5000)


@public.post("/contact", response_model=ContactResponseDTO, status_code=201)
async def submit_contact(request: Request, data: ContactInput):
    email = data.email.strip().lower()
    request.app.state.rate_limiter.check(
        request,
        scope="public:contact",
        limit=request.app.state.settings.rate_limit_contact_per_minute,
        account_key=email,
    )
    if not EMAIL_RE.match(email):
        raise HTTPException(422, "Enter a valid email address")

    async with request.app.state.db.raw_session() as raw:
        row = ContactSubmission(
            name=data.name.strip(),
            email=email,
            company=data.company.strip() if data.company else None,
            topic=data.topic.strip(),
            message=data.message.strip(),
        )
        raw.add(row)
        await raw.flush()
        await raw.refresh(row)

    return ContactResponseDTO(id=row.id, status="received", created_at=row.created_at)


class DetectStackInput(Contract):
    repo_id: UUID


@router.post("/repos/{repo_id}/detect-stack", response_model=StackDetectionDTO)
async def detect_repo_stack_endpoint(request: Request, repo_id: UUID, s: Session):
    repo = await lookup(s, Repository, repo_id)
    install = await lookup(s, GithubInstallation, repo.installation_id)
    if install.suspended_at is not None:
        raise HTTPException(403, "GitHub App installation is suspended")
    access = request.app.state.access(install, repo)
    return await detect_repo_stack(access, repo)


@router.post("/setup/detect-stack", response_model=StackDetectionDTO)
async def detect_setup_stack_endpoint(request: Request, data: DetectStackInput, s: Session):
    return await detect_repo_stack_endpoint(request, data.repo_id, s)


@router.post("/repos/sync", response_model=GitHubSyncResult)
async def sync_repositories_alias(request: Request, s: Session):
    return await github_sync(request, s)


@router.post(
    "/repos/{repo_id}/check-health",
    response_model=RepositoryDTO,
    dependencies=[require_maintainer],
)
async def check_repository_health(request: Request, repo_id: UUID, s: Session):
    repo = await lookup(s, Repository, repo_id)
    await check_repo_activation_health(s, request, repo, fire_alert=True)
    entitlements = await resolve_tenant_entitlements(s, request.app.state.settings)
    return repo_to_dto(repo, entitlements)


@router.post(
    "/repos/{repo_id}/recreate-activation-pr",
    response_model=DeployBotsResponseDTO,
    dependencies=[require_maintainer],
)
async def recreate_activation_pr(request: Request, repo_id: UUID, s: Session):
    repo = await lookup(s, Repository, repo_id)
    install = await lookup(s, GithubInstallation, repo.installation_id)
    if install.suspended_at is not None:
        raise HTTPException(403, "GitHub App installation is suspended")
    access = request.app.state.access(install, repo)
    detected = await detect_repo_stack(access, repo)
    req = DeployBotsRequest(
        stack_preset=detected.stack,  # type: ignore[arg-type]
        base_image=detected.base_image,
        setup_commands=detected.setup_commands,
        verify_setup=detected.verify_setup,
        verify_commands=detected.verify_commands,
        network_allowlist=detected.network_allowlist,
        dry_run=False,
    )
    return await deploy_bots(request, repo_id, req, s)
