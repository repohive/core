import base64
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import ConfigDict, Field, PositiveInt, SecretStr
from repohive_billing import PLANS, Entitlements, UsageMeter
from repohive_billing.stripe_service import BillingPriceError
from repohive_contracts import (
    AgentName,
    AgentRunDTO,
    BillingCheckout,
    InstallationDTO,
    Plan,
    PlanItemDTO,
    RepoPolicy,
    RepositoryDTO,
    RunStatus,
    RunStepDTO,
    UsageSummary,
)
from repohive_contracts.core import Contract
from repohive_contracts.reports import validate_task_dependencies
from repohive_contracts.workflow import JournalSeq
from repohive_db import (
    AgentRun,
    GithubInstallation,
    PlanBoard,
    PlanItem,
    ProviderKey,
    RepoConfig,
    Repository,
    RunStep,
    Tenant,
)
from repohive_github import GitHubBaseReader
from repohive_policy.gates import enabled
from repohive_policy.loader import commit_sha
from sqlalchemy import delete, text
from sqlalchemy.exc import SQLAlchemyError
from stripe import SignatureVerificationError

from .mobile_push import send_tenant_push
from .repo_health import repo_to_dto, resolve_tenant_entitlements
from .repo_activation import (
    check_activation,
    locked_installation,
    locked_repository,
    locked_workspace,
    require_repo_manager,
)
from .runs import dispatch, preflight_new_repository_run, queue_run
from .runtime import (
    Session,
    WorkflowNotRunning,
    WorkflowUnavailable,
    lookup,
    require_maintainer,
    require_owner,
    scoped,
    workspace_access,
)

router = APIRouter(prefix="/api/v1", dependencies=[Depends(workspace_access)])
public = APIRouter(prefix="/api/v1")


class Health(Contract):
    status: str
    database: str
    version: str


@public.get("/health", response_model=Health)
async def health(request: Request, s: Session):
    try:
        await s.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Database unavailable") from exc
    return Health(status="ok", database="ok", version=request.app.version)


@router.get("/installations", response_model=list[InstallationDTO])
async def installations(s: Session):
    return (
        await s.scalars(scoped(s, GithubInstallation).order_by(GithubInstallation.github_id))
    ).all()


class RepoInput(Contract):
    model_config = ConfigDict(extra="ignore")
    installation_id: UUID
    github_id: PositiveInt
    full_name: str = Field(pattern=r"^[\w.-]+/[\w.-]+$")
    default_branch: str = "main"
    is_private: bool = False
    enabled: bool = True
    paused: bool = False
    paused_reason: str | None = None


@router.get("/repos", response_model=list[RepositoryDTO])
async def repos(request: Request, s: Session):
    entitlements = await resolve_tenant_entitlements(s, request.app.state.settings)
    rows = (await s.scalars(scoped(s, Repository).order_by(Repository.full_name))).all()
    return [repo_to_dto(r, entitlements) for r in rows]


@router.get("/repos/{repo_id}", response_model=RepositoryDTO)
async def get_repo_detail(repo_id: UUID, request: Request, s: Session):
    repo = await lookup(s, Repository, repo_id)
    entitlements = await resolve_tenant_entitlements(s, request.app.state.settings)
    return repo_to_dto(repo, entitlements)


@router.post("/repos", response_model=RepositoryDTO, dependencies=[require_maintainer])
async def register(data: RepoInput, request: Request, s: Session):
    await require_repo_manager(request, s)
    tenant = await locked_workspace(s)
    await require_repo_manager(request, s, final=True)
    installation = await locked_installation(s, data.installation_id)
    repo = await s.scalar(
        scoped(s, Repository).where(Repository.github_id == data.github_id).with_for_update()
    )
    self_hosted = request.app.state.settings.self_hosted
    if not self_hosted and (repo is None or repo.installation_id != installation.id):
        raise HTTPException(404, "Repository not found in the linked installation")
    if repo is None:
        repo = Repository(tenant_id=tenant.id, enabled=False)
    metadata = data.model_dump(exclude={"enabled", "paused", "paused_reason"})
    if self_hosted:
        for k, v in metadata.items():
            setattr(repo, k, v)
    if data.enabled:
        await check_activation(request, s, tenant, repo, installation)
    repo.enabled = data.enabled
    repo.paused, repo.paused_reason = data.paused, data.paused_reason
    s.add(repo)
    await s.flush()
    return repo


class RepositoryDeactivation(Contract):
    enabled: Literal[False]


@router.patch("/repos/{repo_id}/activation", response_model=RepositoryDTO, dependencies=[require_maintainer])
async def deactivate_repository(
    repo_id: UUID, data: RepositoryDeactivation, request: Request, s: Session
):
    await require_repo_manager(request, s)
    await locked_workspace(s)
    await require_repo_manager(request, s, final=True)
    repo = await locked_repository(s, repo_id)
    # This is intentionally not a deletion or a workflow cancel operation.
    repo.enabled = data.enabled
    await s.flush()
    return repo


@router.get("/repos/{repo_id}/policy", response_model=RepoPolicy)
async def policy(repo_id: UUID, s: Session):
    await lookup(s, Repository, repo_id)
    row = await s.scalar(
        scoped(s, RepoConfig).where(
            RepoConfig.repo_id == repo_id, RepoConfig.base_sha == "dashboard"
        )
    )
    return RepoPolicy.model_validate(row.policy_json) if row else RepoPolicy()


@router.put("/repos/{repo_id}/policy", response_model=RepoPolicy, dependencies=[require_maintainer])
async def save_policy(repo_id: UUID, data: RepoPolicy, s: Session):
    """Save a dashboard snapshot. Run authorization uses the policy committed at the GitHub base SHA."""
    await lookup(s, Repository, repo_id)
    # Dashboard snapshots are drafts. Only repository commits authorize runs and writes.
    row = await s.scalar(
        scoped(s, RepoConfig).where(
            RepoConfig.repo_id == repo_id, RepoConfig.base_sha == "dashboard"
        )
    )
    if row is None:
        row = RepoConfig(
            tenant_id=s.info["tenant_id"], repo_id=repo_id, base_sha="dashboard", skills_hash=""
        )
        s.add(row)
    row.policy_json = data.model_dump(mode="json")
    await s.flush()
    return data


@router.get("/runs", response_model=list[AgentRunDTO])
async def runs(
    s: Session,
    status: RunStatus | None = None,
    agent: AgentName | None = None,
    repo_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    stmt = scoped(s, AgentRun)
    for col, val in [
        (AgentRun.status, status),
        (AgentRun.agent, agent),
        (AgentRun.repo_id, repo_id),
    ]:
        if val is not None:
            stmt = stmt.where(col == val)
    return (await s.scalars(stmt.order_by(AgentRun.id).limit(limit).offset(offset))).all()


class ManualRun(Contract):
    repo_id: UUID
    agent: AgentName
    request: str = ""
    number: PositiveInt | None = None
    pull_number: PositiveInt | None = None
    base_sha: str | None = Field(None, pattern=r"^[0-9a-f]{40}$")
    require_approval: bool = False
    task_id: UUID | None = None


@router.post("/runs", response_model=AgentRunDTO, status_code=201, dependencies=[require_maintainer])
async def manual_run(request: Request, data: ManualRun):
    state = request.app.state
    async with state.db.tenant_session(request.state.tenant_id) as s:
        repo = await lookup(s, Repository, data.repo_id)
        install = await lookup(s, GithubInstallation, repo.installation_id)
        if not repo.enabled or install.suspended_at:
            raise HTTPException(403, "Repository or installation disabled")
        if repo.paused:
            raise HTTPException(403, "Repository automation is paused")
        await preflight_new_repository_run(request, s)
        access = state.access(install, repo)
        metadata = await access.get("", metadata="read")
        if metadata["id"] != repo.github_id:
            raise HTTPException(403, "Repository registration mismatch")
        number, head, branch = data.pull_number or data.number, None, metadata["default_branch"]
        if data.agent in {"rebase", "review"} and not data.pull_number:
            raise HTTPException(422, "A pull number is required")
        if data.pull_number:
            pr = await access.get(f"/pulls/{data.pull_number}", pull_requests="read")
            if any((pr[k].get("repo") or {}).get("id") != repo.github_id for k in ("base", "head")):
                raise HTTPException(403, "Unexpected PR repository")
            if data.agent == "rebase":
                # pr.base.sha can lag behind the base branch tip; rebase onto the live tip.
                reader = await GitHubBaseReader.at_branch(access, pr["base"]["ref"])
            else:
                reader = GitHubBaseReader(access, pr["base"]["sha"])
            head, branch = commit_sha(pr["head"]["sha"]), pr["base"]["ref"]
        else:
            reader = await GitHubBaseReader.at_branch(access, branch)
        if data.base_sha and data.base_sha != reader.base_sha:
            raise HTTPException(409, "Base commit changed")
        enabled(
            RepoPolicy.model_validate_json(await reader.read(".agents/policy.json") or "{}"),
            data.agent,
        )
        if data.agent == "build" or data.task_id:
            if not data.task_id or data.agent != "build":
                raise HTTPException(422, "Build requires an approved task")
            item = await lookup(s, PlanItem, data.task_id)
            board = await lookup(s, PlanBoard, item.board_id)
            if board.repo_id != repo.id or item.status != "approved":
                raise HTTPException(403, "Task is outside the approved scope")
            number = board.issue_number
        if data.agent == "plan" and number is None:
            raise HTTPException(422, "An issue number is required for a plan")
        repo.is_private, repo.default_branch = metadata["private"], metadata["default_branch"]
        run = await queue_run(
            request,
            s,
            repo,
            data.agent,
            "manual",
            reader.base_sha,
            dict(
                request=data.request,
                number=number,
                base_branch=branch,
                head_sha=head,
                require_approval=data.require_approval,
            ),
            task_id=data.task_id,
        )
    if data.require_approval:
        async with request.app.state.db.tenant_session(run.tenant_id) as push_s:
            await send_tenant_push(
                push_s,
                title="Approval Required",
                body=f"{repo.full_name} ({data.agent}) requires your approval.",
                channel_id="approvals",
                data={"route": "/dashboard/approvals", "run_id": str(run.id)},
            )
    await dispatch(request, run.id, run.tenant_id)
    return run


@router.get("/runs/{run_id}", response_model=AgentRunDTO)
async def get_run(run_id: UUID, s: Session):
    return await lookup(s, AgentRun, run_id)


@router.get("/runs/{run_id}/steps", response_model=list[RunStepDTO])
async def steps(run_id: UUID, s: Session):
    await lookup(s, AgentRun, run_id)
    return (
        await s.scalars(scoped(s, RunStep).where(RunStep.run_id == run_id).order_by(RunStep.seq))
    ).all()


class PlanCreate(Contract):
    repo_id: UUID
    issue_number: PositiveInt
    key: str = Field(min_length=1)
    title: str = Field(min_length=1)
    position: int = Field(ge=0)
    file_scope: list[str] = Field(min_length=1)
    depends_on: list[str] = []


class PlanPatch(Contract):
    title: str | None = Field(None, min_length=1)
    status: Literal["pending", "approved", "done", "canceled"] | None = None
    file_scope: list[str] | None = Field(None, min_length=1)
    depends_on: list[str] | None = None


class PlanItemView(PlanItemDTO):
    key: str


async def check_board(s: Session, board_id: UUID):
    items = (await s.scalars(scoped(s, PlanItem).where(PlanItem.board_id == board_id))).all()
    try:
        validate_task_dependencies({item.key: item.depends_on for item in items})
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/plans", response_model=list[PlanItemView])
async def plans(s: Session, repo_id: UUID | None = None):
    stmt = scoped(s, PlanItem)
    if repo_id:
        stmt = stmt.join(PlanBoard, PlanItem.board_id == PlanBoard.id).where(
            PlanBoard.repo_id == repo_id
        )
    return (await s.scalars(stmt.order_by(PlanItem.board_id, PlanItem.position))).all()


@router.post("/plans", response_model=PlanItemView, status_code=201, dependencies=[require_maintainer])
async def create_plan(data: PlanCreate, s: Session):
    await lookup(s, Repository, data.repo_id)
    tid = s.info["tenant_id"]
    board = await s.scalar(
        scoped(s, PlanBoard)
        .where(PlanBoard.repo_id == data.repo_id, PlanBoard.issue_number == data.issue_number)
        .with_for_update()
    )
    if board is None:
        board = PlanBoard(repo_id=data.repo_id, tenant_id=tid, issue_number=data.issue_number)
        s.add(board)
        await s.flush()
    item = PlanItem(
        tenant_id=tid, board_id=board.id, **data.model_dump(exclude={"repo_id", "issue_number"})
    )
    s.add(item)
    await s.flush()
    await check_board(s, item.board_id)
    return item


@router.patch("/plans/{plan_id}", response_model=PlanItemView, dependencies=[require_maintainer])
async def patch_plan(plan_id: UUID, data: PlanPatch, s: Session):
    item = await lookup(s, PlanItem, plan_id)
    await s.scalar(scoped(s, PlanBoard).where(PlanBoard.id == item.board_id).with_for_update())
    for k, v in data.model_dump(exclude_unset=True).items():
        if v is None:
            raise HTTPException(422, f"{k} cannot be null")
        setattr(item, k, v)
    await s.flush()
    await check_board(s, item.board_id)
    return item


@router.delete("/plans/{plan_id}", status_code=204, response_class=Response, dependencies=[require_maintainer])
async def delete_plan_item(plan_id: UUID, s: Session):
    item = await lookup(s, PlanItem, plan_id)
    await s.scalar(scoped(s, PlanBoard).where(PlanBoard.id == item.board_id).with_for_update())
    await s.delete(item)
    await s.flush()
    await check_board(s, item.board_id)
    return Response(status_code=204)


class UsageView(UsageSummary):
    sandbox_minutes: Decimal
    plan: Plan
    limits: Entitlements | None


@router.get("/usage", response_model=UsageView)
async def usage(s: Session, request: Request):
    total = await UsageMeter(s).monthly_summary(datetime.now(UTC))
    tenant = await s.get(Tenant, s.info["tenant_id"])
    if tenant is None:
        raise HTTPException(404, "Tenant not found")
    return UsageView(
        **total.model_dump(),
        sandbox_minutes=total.sandbox_seconds / 60,
        plan=tenant.plan,
        limits=None if request.app.state.settings.self_hosted else PLANS[tenant.plan],
    )


@router.get("/billing/plans", response_model=dict[Plan, Entitlements])
async def billing_plans():
    return PLANS


class CheckoutInput(Contract):
    plan: Plan
    request_id: UUID = Field(default_factory=uuid4)


def billing_service(request):
    if request.app.state.billing is None:
        raise HTTPException(503, "Stripe billing is not configured")
    return request.app.state.billing


@router.post("/billing/checkout", response_model=BillingCheckout, dependencies=[require_owner])
async def checkout(request: Request, data: CheckoutInput):
    try:
        return await billing_service(request).checkout(
            request.state.tenant_id, data.plan, data.request_id
        )
    except BillingPriceError as exc:
        raise HTTPException(503, "Billing price configuration unavailable") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/billing/portal", response_model=BillingCheckout, dependencies=[require_owner])
async def portal(request: Request):
    settings = request.app.state.settings
    try:
        url = await billing_service(request).portal(request.state.tenant_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return BillingCheckout(url=url, self_hosted=settings.self_hosted)


@public.post(
    "/billing/webhook",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"type": "object", "description": "Signed Stripe event."}
                }
            },
        }
    },
)
async def stripe_webhook(request: Request, stripe_signature: str = Header("")) -> dict[str, str]:
    try:
        await billing_service(request).sync_webhook(await request.body(), stripe_signature)
    except BillingPriceError as exc:
        raise HTTPException(503, "Billing price configuration unavailable") from exc
    except (SignatureVerificationError, ValueError) as exc:
        raise HTTPException(400, "Invalid Stripe webhook") from exc
    return {"status": "ok"}


class ApprovalInput(Contract):
    github_user_token: SecretStr


@router.post("/runs/{run_id}/approve", status_code=204, response_class=Response, dependencies=[require_maintainer])
async def approve_run(run_id: UUID, data: ApprovalInput, request: Request, s: Session):
    run = await lookup(s, AgentRun, run_id)
    checkpoints = {
        step.seq: step.output or {}
        for step in await s.scalars(scoped(s, RunStep).where(
            RunStep.run_id == run.id, RunStep.seq.in_([JournalSeq.BASE_POLICY, JournalSeq.VERIFY])
        ))
    }
    if (
        run.status != RunStatus.VERIFYING
        or not checkpoints.get(JournalSeq.BASE_POLICY, {}).get("require_approval")
        or checkpoints.get(JournalSeq.VERIFY, {}).get("status") not in {"passed", "skipped"}
    ):
        raise HTTPException(409, "This run is not waiting for approval")
    repo = await lookup(s, Repository, run.repo_id)
    installation = await lookup(s, GithubInstallation, repo.installation_id)
    if not repo.enabled or installation.suspended_at:
        raise HTTPException(403, "Repository or installation disabled")
    async with httpx.AsyncClient() as client:
        identity = await client.get(
            "https://api.github.com/user",
            headers={"Authorization": f"Bearer {data.github_user_token.get_secret_value()}"},
        )
    if identity.status_code != 200 or identity.json().get("type") != "User":
        raise HTTPException(403, "GitHub user authentication failed")
    login = identity.json()["login"]
    if not await request.app.state.access(installation, repo).can_push(login):
        raise HTTPException(403, "Maintainer access required")
    try:
        await request.app.state.starter.approve(run.workflow_id, login)
    except WorkflowNotRunning as exc:
        raise HTTPException(409, "No paused workflow is waiting for this run") from exc
    except WorkflowUnavailable as exc:
        raise HTTPException(503, "Workflow service unavailable") from exc
    return Response(status_code=204)


class ProviderInput(Contract):
    provider: str = Field(pattern=r"^[a-z0-9_][-a-z0-9_]{0,63}$")
    key: SecretStr = Field(min_length=1)


@router.put("/billing/provider-key", status_code=204, response_class=Response, dependencies=[require_owner])
async def put_provider_key(data: ProviderInput, request: Request, s: Session):
    from repohive_llm import ProviderKeyVault

    settings = request.app.state.settings
    tid = s.info["tenant_id"]
    tenant = await s.get(Tenant, tid)
    if not settings.self_hosted and not PLANS[tenant.plan].byok:
        raise HTTPException(403, "BYOK is unavailable on this plan")
    if not settings.provider_wrapping_keys:
        raise HTTPException(503, "Configure provider wrapping keys on the API and worker")
    keys = {
        version: base64.b64decode(key.get_secret_value(), validate=True)
        for version, key in settings.provider_wrapping_keys.items()
    }
    vault = ProviderKeyVault(request.app.state.db, keys, settings.provider_key_version)
    await vault.put(tid, data.provider, data.key)
    return Response(status_code=204)


@router.delete("/billing/provider-key", status_code=204, response_class=Response, dependencies=[require_owner])
async def disable_byok(s: Session):
    await s.execute(delete(ProviderKey).where(ProviderKey.tenant_id == s.info["tenant_id"]))
    return Response(status_code=204)
