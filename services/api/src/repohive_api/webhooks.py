import json
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, HTTPException, Request
from jwt.exceptions import InvalidKeyError
from pydantic import ValidationError
from repohive_contracts import (
    WEBHOOK_MODELS,
    InstallationPayload,
    InstallationRepositoriesPayload,
    IssueCommentPayload,
    IssuesPayload,
    PullRequestPayload,
    PullRequestReviewPayload,
    PushPayload,
    RepoPolicy,
)
from repohive_contracts.core import Contract
from repohive_db import (
    AgentRun,
    Database,
    GithubInstallation,
    GithubInstallationRoute,
    Repository,
    TenantSlugRoute,
    WebhookDelivery,
    WorkspaceSettings,
)
from repohive_db.github_app import github_app_credentials
from repohive_github import GitHubBaseReader, verify_signature
from repohive_policy import authorize_trigger
from repohive_policy.gates import enabled
from repohive_policy.loader import commit_sha
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .github_installations import GITHUB_API, app_headers
from .repo_activation import locked_workspace
from .runs import dispatch, preflight_new_repository_run, queue_run
from .runtime import scoped, tenant_ids
from .security import decrypt_secret

router = APIRouter()


async def sync_installation(s, event, request: Request, *, hosted_app_configured: bool) -> bool:
    tid = s.info["tenant_id"]
    # Deliveries are deduplicated before this call. Fence installation and
    # repository mutations with the same workspace row as activation/dispatch.
    await locked_workspace(s)
    info = event.installation
    install = await s.scalar(
        scoped(s, GithubInstallation).where(GithubInstallation.github_id == info.id).with_for_update()
    )
    if install is None:
        if hosted_app_configured:
            # A workspace chooses its own webhook secret. Before creating a link,
            # require proof from its own App, never the shared Cloud credentials.
            settings = request.app.state.settings
            app = github_app_credentials(settings, await s.get(WorkspaceSettings, tid))
            if app.source != "workspace" or app.app_id == settings.github_app_id:
                return False
            try:
                headers = app_headers(app)
            except (ValueError, InvalidKeyError) as exc:
                raise HTTPException(502, "Invalid workspace GitHub App credentials") from exc
            response = await request.app.state.github_http.get(
                f"{GITHUB_API}/app/installations/{info.id}", headers=headers
            )
            if response.status_code in (403, 404):
                return False
            response.raise_for_status()
        install = GithubInstallation(tenant_id=tid, github_id=info.id)
        s.add(install)
    install.account_login, install.permissions = info.account.login, info.permissions
    if event.action in {"deleted", "suspend"}:
        install.suspended_at = datetime.now(UTC)
    elif event.action in {"created", "unsuspend"}:
        install.suspended_at = None
    await s.flush()
    removed = []
    if isinstance(event, InstallationRepositoriesPayload):
        added = event.repositories_added
        removed = [repo.id for repo in event.repositories_removed]
    else:
        added = event.repositories
    if removed or event.action == "deleted":
        stmt = update(Repository).where(
            Repository.tenant_id == tid, Repository.installation_id == install.id
        )
        if removed:
            stmt = stmt.where(Repository.github_id.in_(removed))
        await s.execute(stmt.values(enabled=False))
    for item in added:
        repo = await s.scalar(scoped(s, Repository).where(Repository.github_id == item.id))
        if repo is None:
            repo = Repository(tenant_id=tid, github_id=item.id, default_branch="main")
            s.add(repo)
        if repo.installation_id != install.id:
            repo.enabled = False
        repo.installation_id, repo.full_name, repo.is_private = (
            install.id,
            item.full_name,
            item.private,
        )
    return True


async def trigger(s, request, event_name, event, delivery, *, replay: bool = False):
    repo = await s.scalar(scoped(s, Repository).where(Repository.github_id == event.repository.id))
    if not repo or not repo.enabled or repo.paused:
        return None
    install = await s.scalar(
        scoped(s, GithubInstallation).where(GithubInstallation.id == repo.installation_id)
    )
    if install.github_id != event.installation.id or install.suspended_at:
        raise HTTPException(403, "Installation unavailable")
    await preflight_new_repository_run(request, s)
    access = request.app.state.access(install, repo)
    subject = getattr(event, "pull_request", None) or getattr(event, "issue", None)
    kind, value = "event", event_name
    pr = None
    if isinstance(event, IssueCommentPayload):
        if event.action != "created" or not (event.comment.body or "").strip().startswith("/"):
            return None
        kind, value = "command", event.comment.body.strip()
        if event.issue.pull_request is not None:
            pr = await access.get(f"/pulls/{event.issue.number}", pull_requests="read")
    elif isinstance(event, PushPayload):
        if event.deleted or not event.ref.startswith("refs/heads/"):
            return None
        head = event.ref.removeprefix("refs/heads/")
        pulls = await access.get(
            "/pulls",
            params={"state": "open", "head": f"{repo.full_name.split('/')[0]}:{head}"},
            pull_requests="read",
        )
        pr = next(
            (p for p in pulls if p["head"]["sha"] == event.after and p["head"]["ref"] == head), None
        )
        if pr is None:
            return None
    elif event.action == "labeled" and getattr(event, "label", None):
        kind, value = "label", event.label.name
    elif isinstance(event, PullRequestReviewPayload):
        if event.action != "submitted" or event.review.commit_id != event.pull_request.head.sha:
            return None
    elif isinstance(event, PullRequestPayload):
        if (
            event.action not in {"opened", "reopened", "synchronize", "ready_for_review"}
            or event.pull_request.draft
        ):
            return None
    elif isinstance(event, IssuesPayload) and event.action not in {"opened", "reopened"}:
        return None
    if isinstance(event, PullRequestPayload):
        pr = event.pull_request.model_dump()
    fork = event.repository.fork
    head_sha = None
    base_branch = event.repository.default_branch
    if pr:
        if (pr["base"].get("repo") or {}).get("id") != repo.github_id:
            raise HTTPException(403, "Unexpected PR base")
        fork |= (pr["head"].get("repo") or {}).get("id") != repo.github_id
        reader = GitHubBaseReader(access, pr["base"]["sha"])
        base_branch, head_sha = pr["base"]["ref"], commit_sha(pr["head"]["sha"])
    else:
        reader = await GitHubBaseReader.resolve(access)
    policy = RepoPolicy.model_validate_json(await reader.read(".agents/policy.json") or "{}")
    sender = event.sender
    author = getattr(event, "comment", None) or getattr(event, "review", None) or subject
    association = (
        author.author_association if author and author.user.id == sender.id else "COLLABORATOR"
    )
    agent = authorize_trigger(
        policy,
        kind=kind,
        value=value,
        login=sender.login,
        association=association,
        live_permission=await access.permission(sender.login),
        bot=sender.type != "User",
        fork=fork,
    )
    if agent in {"review", "rebase"} and not pr:
        return None
    if agent == "rebase" and pr:
        # pr.base.sha is the base tip recorded when the PR last changed, not the
        # current base branch tip, so pin the rebase target to the live branch.
        reader = await GitHubBaseReader.at_branch(access, pr["base"]["ref"])
        policy = RepoPolicy.model_validate_json(await reader.read(".agents/policy.json") or "{}")
        enabled(policy, agent)
    # Signed repository metadata supersedes the installation's abbreviated repository list.
    repo.is_private, repo.default_branch = event.repository.private, event.repository.default_branch
    if pr is not None:
        number, title, body = pr["number"], pr.get("title"), pr.get("body")
    elif isinstance(event, IssuesPayload):
        number, title, body = event.issue.number, event.issue.title, event.issue.body
    else:
        return None
    context = dict(
        actor=sender.login,
        number=number,
        head_sha=head_sha,
        base_branch=base_branch,
        request="\n".join(filter(None, [title, body, value if kind == "command" else None])),
    )
    return await queue_run(
        request, s, repo, agent, kind, reader.base_sha, context, delivery, replay=replay
    )


async def _linked_tenant(db: Database, default_tenant_id: UUID, body: bytes) -> UUID | None:
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise HTTPException(422, "Invalid event payload") from exc
    install = payload.get("installation") if isinstance(payload, dict) else None
    github_id = install.get("id") if isinstance(install, dict) else None
    if type(github_id) is not int or not 0 < github_id < 2**63:
        return None

    for candidate in await tenant_ids(db, default_tenant_id):
        async with db.tenant_session(candidate) as s:
            linked = await s.scalar(
                select(GithubInstallation.id).where(
                    GithubInstallation.tenant_id == candidate,
                    GithubInstallation.github_id == github_id,
                )
            )
        if linked is not None:
            return candidate
    return None


class DeliveryResult(Contract):
    status: Literal["queued", "duplicate", "synced", "ignored", "ignored_unlinked"]
    run_id: UUID | None = None


@router.post(
    "/webhooks/github",
    response_model=DeliveryResult,
    response_model_exclude_none=True,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "description": "GitHub event payload identified by X-GitHub-Event.",
                    }
                }
            },
        }
    },
)
async def github(
    request: Request,
    x_hub_signature_256: str | None = Header(None),
    x_github_delivery: str | None = Header(None),
    x_github_event: str | None = Header(None),
):
    body = await request.body()
    settings = request.app.state.settings
    secret_key = settings.repohive_secret_key.get_secret_value()
    tid: UUID | None = getattr(request.state, 'verified_webhook_tenant_id', None)
    db = request.app.state.db
    server = github_app_credentials(settings)
    if tid is not None:
        pass
    elif server.webhook_secret and verify_signature(
        server.webhook_secret.encode(), body, x_hub_signature_256
    ):
        tid = await _linked_tenant(db, settings.default_tenant_id, body)
        if tid is None:
            return {"status": "ignored_unlinked"}
    elif x_hub_signature_256 and x_hub_signature_256.startswith("sha256="):
        # O(1) candidate lookup via installation.id route or default tenant (RH-12)
        candidate: UUID | None = None
        try:
            raw_obj = json.loads(body)
            inst_id = (
                raw_obj.get("installation", {}).get("id")
                if isinstance(raw_obj, dict) and isinstance(raw_obj.get("installation"), dict)
                else None
            )
        except ValueError:
            inst_id = None
        if isinstance(inst_id, int):
            async with db.raw_session() as raw:
                route = await raw.get(GithubInstallationRoute, inst_id)
                if route is not None:
                    candidate = route.tenant_id
        candidates: list[UUID] = []
        if candidate is not None:
            candidates.append(candidate)
        if settings.default_tenant_id not in candidates:
            candidates.append(settings.default_tenant_id)
        # Only inspect non-default tenants that explicitly configured a custom webhook secret
        # (0 rows in standard cloud mode -> O(1)).
        async with db.raw_session() as raw:
            custom_tids = (
                await raw.scalars(
                    select(WorkspaceSettings.tenant_id).where(
                        WorkspaceSettings.github_webhook_secret_enc.is_not(None)
                    )
                )
            ).all()
        for ct in custom_tids:
            if ct not in candidates:
                candidates.append(ct)
        for cand in candidates:
            async with db.tenant_session(cand) as s:
                encrypted = await s.scalar(
                    select(WorkspaceSettings.github_webhook_secret_enc).where(
                        WorkspaceSettings.tenant_id == cand
                    )
                )
            if encrypted:
                wh_secret = decrypt_secret(secret_key, cand, "github_webhook_secret", encrypted)
                if wh_secret and verify_signature(wh_secret.encode(), body, x_hub_signature_256):
                    tid = cand
                    break
    if tid is None:
        raise HTTPException(401, "Invalid GitHub signature")
    if not x_github_delivery or not x_github_event:
        raise HTTPException(400, "Missing delivery or event header")
    run_id = None
    rejection = None
    try:
        parsed_payload = json.loads(body)
        if not isinstance(parsed_payload, dict):
            parsed_payload = None
    except ValueError:
        parsed_payload = None
    repo_full_name = (
        (parsed_payload.get("repository") or {}).get("full_name")
        if isinstance(parsed_payload, dict)
        and isinstance(parsed_payload.get("repository"), dict)
        else None
    )
    async with request.app.state.db.tenant_session(tid) as s:
        insert = pg_insert if s.get_bind().dialect.name == "postgresql" else sqlite_insert
        delivery_id = await s.scalar(
            insert(WebhookDelivery)
            .values(
                id=uuid4(),
                tenant_id=tid,
                delivery_id=x_github_delivery,
                event=x_github_event,
                repo_full_name=repo_full_name,
                payload_json=parsed_payload,
            )
            .on_conflict_do_nothing(index_elements=["delivery_id"])
            .returning(WebhookDelivery.id)
        )
        if delivery_id is None:
            run_id = await s.scalar(
                scoped(s, AgentRun)
                .join(WebhookDelivery, AgentRun.delivery_id == WebhookDelivery.id)
                .where(WebhookDelivery.delivery_id == x_github_delivery)
                .with_only_columns(AgentRun.id)
            )
            response = {"status": "duplicate"}
        elif model := WEBHOOK_MODELS.get(x_github_event):
            try:
                event = model.model_validate_json(body)
            except ValidationError as exc:
                raise HTTPException(422, "Invalid event payload") from exc
            if isinstance(event, (InstallationPayload, InstallationRepositoriesPayload)):
                synced = await sync_installation(
                    s, event, request, hosted_app_configured=server.configured
                )
                response = {"status": "synced" if synced else "ignored_unlinked"}
            else:
                delivery = await s.get(WebhookDelivery, delivery_id)
                try:
                    run = await trigger(s, request, x_github_event, event, delivery)
                except PermissionError as exc:
                    rejection = HTTPException(403, str(exc))
                except HTTPException as exc:
                    quota_hold = (exc.status_code == 409 and isinstance(exc.detail, dict)
                                  and exc.detail.get("code") == "repo_limit_reached")
                    if exc.status_code != 403 and not quota_hold:
                        raise
                    rejection = exc
                else:
                    run_id = run.id if run else None
                response = (
                    {"status": "queued", "run_id": run_id} if run_id else {"status": "ignored"}
                )
        else:
            response = {"status": "ignored"}
    if rejection:
        raise rejection
    if run_id and not await dispatch(request, run_id, tid):
        raise HTTPException(503, "Workflow dispatch pending")
    return response

async def replay_stored_webhook(
    request: Request,
    s,
    delivery: WebhookDelivery,
) -> tuple[str, UUID | None, str | None]:
    """Re-process a stored webhook delivery through the real dispatch logic."""
    payload = delivery.payload_json
    if not isinstance(payload, dict):
        return "failed", None, "Stored webhook payload is missing"

    base_event = delivery.event.split(".", 1)[0]
    model = WEBHOOK_MODELS.get(base_event)
    if model is None:
        return "replayed", None, None

    try:
        event = model.model_validate(payload)
    except ValidationError as exc:
        if "installation" not in payload or "sender" not in payload:
            return "replayed", None, None
        msg = exc.errors()[0].get("msg", "validation error") if exc.errors() else "validation error"
        return "failed", None, f"Invalid stored webhook payload: {msg}"

    settings = request.app.state.settings
    server = github_app_credentials(settings)
    if isinstance(event, (InstallationPayload, InstallationRepositoriesPayload)):
        try:
            await sync_installation(s, event, request, hosted_app_configured=server.configured)
        except HTTPException as exc:
            return "failed", None, str(exc.detail)
        return "replayed", None, None

    try:
        run = await trigger(s, request, base_event, event, delivery, replay=True)
    except PermissionError as exc:
        return "failed", None, str(exc)
    except HTTPException as exc:
        return "failed", None, str(exc.detail)
    except Exception as exc:
        return "failed", None, f"{type(exc).__name__}: {exc}"

    return "replayed", (run.id if run else None), None


@router.post(
    "/webhooks/github/{tenant_slug}",
    response_model=DeliveryResult,
    response_model_exclude_none=True,
)
async def github_tenant(
    tenant_slug: str,
    request: Request,
    x_hub_signature_256: str | None = Header(None),
    x_github_delivery: str | None = Header(None),
    x_github_event: str | None = Header(None),
):
    body = await request.body()
    settings = request.app.state.settings
    secret_key = settings.repohive_secret_key.get_secret_value()
    db = request.app.state.db
    async with db.raw_session() as raw:
        route = await raw.get(TenantSlugRoute, tenant_slug.strip())
    if route is None:
        raise HTTPException(401, "Invalid GitHub signature")
    candidate = route.tenant_id
    verified = False
    server = github_app_credentials(settings)
    if server.webhook_secret and verify_signature(
        server.webhook_secret.encode(), body, x_hub_signature_256
    ):
        verified = True
    elif x_hub_signature_256 and x_hub_signature_256.startswith("sha256="):
        async with db.tenant_session(candidate) as s:
            encrypted = await s.scalar(
                select(WorkspaceSettings.github_webhook_secret_enc).where(
                    WorkspaceSettings.tenant_id == candidate
                )
            )
        if encrypted:
            wh_secret = decrypt_secret(secret_key, candidate, "github_webhook_secret", encrypted)
            if wh_secret and verify_signature(wh_secret.encode(), body, x_hub_signature_256):
                verified = True
    if not verified:
        raise HTTPException(401, "Invalid GitHub signature")
    request.state.verified_webhook_tenant_id = candidate
    return await github(request, x_hub_signature_256, x_github_delivery, x_github_event)
