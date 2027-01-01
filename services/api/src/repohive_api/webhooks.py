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
    PlanBoard,
    PlanItem,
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
from .plan_boards import _compute_board_status, find_next_ready_task
from .repo_activation import locked_workspace
from .repo_health import check_repo_activation_health
from .runs import dispatch, preflight_new_repository_run, queue_run
from .runtime import scoped, tenant_ids
from .security import decrypt_secret

router = APIRouter()


async def _best_effort_issue_comment(access, issue_number: int | None, body: str) -> None:
    if issue_number is None:
        return
    try:
        await access.post(
            f"/issues/{issue_number}/comments",
            json={"body": body},
            issues="write",
        )
    except Exception:
        pass


async def _best_effort_react_eyes(access, comment_id: int | None) -> None:
    if comment_id is None:
        return
    try:
        await access.post(
            f"/issues/comments/{comment_id}/reactions",
            json={"content": "eyes"},
            issues="write",
        )
    except Exception:
        pass


def _delivery_rejection_status(detail: str) -> str:
    low = detail.lower()
    if any(k in low for k in ("plan", "upgrade", "team", "enterprise", "entitlement", "feature")):
        return "plan_gated"
    if any(k in low for k in ("permission", "collaborator", "maintainer", "write access", "unauthorized", "bot")):
        return "unauthorized"
    return "rejected"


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
        await s.execute(stmt.values(enabled=False, activation_status="app_access_lost", activation_error="Repository removed from GitHub App installation."))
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
    dashboard_url = request.app.state.settings.dashboard_url.rstrip("/")
    repo = await s.scalar(scoped(s, Repository).where(Repository.github_id == event.repository.id))
    is_slash_comment = (
        isinstance(event, IssueCommentPayload)
        and event.action == "created"
        and (event.comment.body or "").strip().startswith("/")
    )
    if not repo or not repo.enabled or repo.paused:
        if is_slash_comment and repo is not None:
            install = await s.scalar(
                scoped(s, GithubInstallation).where(GithubInstallation.id == repo.installation_id)
            )
            if install is not None and install.suspended_at is None:
                access = request.app.state.access(install, repo)
                reason = (
                    "Repository is paused in RepoHive."
                    if repo.paused
                    else "RepoHive isn't activated on this repository yet."
                )
                if delivery is not None:
                    delivery.status = "not_activated" if not repo.paused else "ignored"
                    delivery.error_message = reason
                await _best_effort_issue_comment(
                    access,
                    event.issue.number,
                    f"{reason} Manage repository activation at {dashboard_url}/dashboard/repos.",
                )
        return None
    install = await s.scalar(
        scoped(s, GithubInstallation).where(GithubInstallation.id == repo.installation_id)
    )
    if install.github_id != event.installation.id or install.suspended_at:
        raise HTTPException(403, "Installation unavailable")
    if isinstance(event, PushPayload) and not event.deleted:
        pushed_branch = event.ref.removeprefix("refs/heads/")
        if pushed_branch == (repo.default_branch or "main"):
            try:
                await check_repo_activation_health(s, request, repo, fire_alert=True)
            except Exception:
                pass

    if (
        isinstance(event, PullRequestPayload)
        and event.action == "closed"
        and bool(getattr(event.pull_request, "merged", False))
    ):
        pr_num = event.pull_request.number
        linked_item = await s.scalar(
            scoped(s, PlanItem)
            .join(PlanBoard, PlanItem.board_id == PlanBoard.id)
            .where(PlanBoard.repo_id == repo.id, PlanItem.pr_number == pr_num)
        )
        if linked_item is not None:
            linked_item.pr_merged = True
            linked_item.status = "done"
            board = await s.get(PlanBoard, linked_item.board_id)
            tasks = (
                await s.scalars(scoped(s, PlanItem).where(PlanItem.board_id == linked_item.board_id))
            ).all()
            if board is not None:
                board.status = _compute_board_status(tasks)
                await s.flush()
                if board.auto_run_next:
                    next_task, _ = find_next_ready_task(tasks)
                    if next_task is not None:
                        access = request.app.state.access(install, repo)
                        reader = await GitHubBaseReader.at_branch(access, repo.default_branch or "main")
                        ctx = dict(
                            actor=event.sender.login,
                            number=board.issue_number,
                            issue_title=board.issue_title,
                            head_sha=None,
                            base_branch=repo.default_branch or "main",
                            request=(
                                f"Implement approved plan task {next_task.key}: {next_task.title}\n"
                                f"Issue #{board.issue_number}: {board.issue_title or ''}\n"
                                f"{next_task.description or ''}"
                            ).strip(),
                        )
                        next_task.status = "in_progress"
                        board.status = "in_progress"
                        return await queue_run(
                            request,
                            s,
                            repo,
                            "build",
                            "auto_next",
                            reader.base_sha,
                            ctx,
                            delivery,
                            task_id=next_task.id,
                            replay=replay,
                        )
        return None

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

    raw_policy = await reader.read(".agents/policy.json")
    if not raw_policy and is_slash_comment:
        if delivery is not None:
            delivery.status = "not_activated"
            delivery.error_message = ".agents/policy.json not found on default branch"
        await _best_effort_issue_comment(
            access,
            event.issue.number,
            f"RepoHive isn't activated on this repository yet (`.agents/policy.json` is missing from `{base_branch}`). "
            f"Activate it at {dashboard_url}/dashboard/repos.",
        )
        return None
    policy = RepoPolicy.model_validate_json(raw_policy or "{}")
    sender = event.sender
    author = getattr(event, "comment", None) or getattr(event, "review", None) or subject
    association = (
        author.author_association if author and author.user.id == sender.id else "COLLABORATOR"
    )
    issue_num_for_reply = (
        event.issue.number
        if isinstance(event, (IssueCommentPayload, IssuesPayload))
        else (pr["number"] if pr else None)
    )
    try:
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
    except PermissionError as exc:
        if is_slash_comment:
            if delivery is not None:
                delivery.status = _delivery_rejection_status(str(exc))
                delivery.error_message = str(exc)
            await _best_effort_issue_comment(
                access,
                issue_num_for_reply,
                f"RepoHive could not run `{value.split()[0]}`: {exc}",
            )
        raise
    if agent in {"review", "rebase"} and not pr:
        return None
    if agent == "rebase" and pr:
        reader = await GitHubBaseReader.at_branch(access, pr["base"]["ref"])
        policy = RepoPolicy.model_validate_json(await reader.read(".agents/policy.json") or "{}")
        enabled(policy, agent)
    repo.is_private, repo.default_branch = event.repository.private, event.repository.default_branch
    if pr is not None:
        number, title, body = pr["number"], pr.get("title"), pr.get("body")
    elif isinstance(event, (IssuesPayload, IssueCommentPayload)):
        number, title, body = event.issue.number, event.issue.title, event.issue.body
    else:
        return None

    if agent == "plan" and is_slash_comment:
        await _best_effort_react_eyes(access, getattr(event.comment, "id", None))

    task_id = None
    extra_request = None
    if agent == "build":
        parts = value.split() if kind == "command" else []
        requested_key = parts[1].strip() if len(parts) > 1 else None
        board = await s.scalar(
            scoped(s, PlanBoard).where(
                PlanBoard.repo_id == repo.id, PlanBoard.issue_number == number
            )
        )
        if board is None:
            msg = "No plan board exists for this issue yet. Comment `/plan` first to generate tasks."
            if delivery is not None:
                delivery.status = "ignored"
                delivery.error_message = msg
            await _best_effort_issue_comment(access, number, msg)
            return None
        tasks = (
            await s.scalars(scoped(s, PlanItem).where(PlanItem.board_id == board.id))
        ).all()
        target_task, reason = find_next_ready_task(tasks, requested_key)
        if target_task is None:
            msg = reason or "No approved task is ready to build."
            if delivery is not None:
                delivery.status = "ignored"
                delivery.error_message = msg
            await _best_effort_issue_comment(
                access,
                number,
                f"{msg} View board: {dashboard_url}/dashboard/plans?board={board.id}",
            )
            return None
        task_id = target_task.id
        target_task.status = "in_progress"
        board.status = "in_progress"
        extra_request = (
            f"Implement approved plan task {target_task.key}: {target_task.title}\n"
            f"{target_task.description or ''}\n"
            f"Allowed file scope: {', '.join(target_task.file_scope)}"
        ).strip()

    context = dict(
        actor=sender.login,
        number=number,
        issue_title=title,
        head_sha=head_sha,
        base_branch=base_branch,
        request="\n".join(
            filter(None, [title, body, extra_request, value if kind == "command" else None])
        ),
    )
    try:
        return await queue_run(
            request,
            s,
            repo,
            agent,
            kind,
            reader.base_sha,
            context,
            delivery,
            task_id=task_id,
            replay=replay,
        )
    except HTTPException as exc:
        if is_slash_comment and exc.status_code in {402, 403, 409}:
            detail_str = str(exc.detail)
            status_val = _delivery_rejection_status(detail_str)
            if delivery is not None:
                delivery.status = status_val
                delivery.error_message = detail_str
            upgrade_hint = (
                f" Upgrade your plan at {dashboard_url}/dashboard/billing."
                if status_val == "plan_gated"
                else ""
            )
            await _best_effort_issue_comment(
                access,
                number,
                f"RepoHive could not start `{agent}`: {detail_str}.{upgrade_hint}",
            )
        raise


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
                delivery = await s.get(WebhookDelivery, delivery_id)
                if delivery is not None:
                    delivery.status = "synced" if synced else "ignored_unlinked"
                response = {"status": "synced" if synced else "ignored_unlinked"}
            else:
                delivery = await s.get(WebhookDelivery, delivery_id)
                try:
                    run = await trigger(s, request, x_github_event, event, delivery)
                except PermissionError as exc:
                    if delivery is not None and delivery.status == "processed":
                        delivery.status = _delivery_rejection_status(str(exc))
                        delivery.error_message = str(exc)
                    rejection = HTTPException(403, str(exc))
                except HTTPException as exc:
                    quota_hold = (exc.status_code == 409 and isinstance(exc.detail, dict)
                                  and exc.detail.get("code") == "repo_limit_reached")
                    if exc.status_code != 403 and not quota_hold:
                        raise
                    if delivery is not None and delivery.status == "processed":
                        delivery.status = _delivery_rejection_status(str(exc.detail))
                        delivery.error_message = str(exc.detail)
                    rejection = exc
                else:
                    run_id = run.id if run else None
                    if delivery is not None and delivery.status == "processed":
                        delivery.status = "queued" if run_id else "ignored"
                response = (
                    {"status": "queued", "run_id": run_id} if run_id else {"status": "ignored"}
                )
        else:
            delivery = await s.get(WebhookDelivery, delivery_id)
            if delivery is not None:
                delivery.status = "ignored"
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
