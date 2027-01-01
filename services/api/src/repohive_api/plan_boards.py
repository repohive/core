from __future__ import annotations

import re
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import Field
from repohive_contracts import (
    AgentRunDTO,
    PlanBoardDetailDTO,
    PlanBoardSummaryDTO,
    PlanTaskDetailDTO,
    RunStatus,
)
from repohive_contracts.reports import validate_task_dependencies
from repohive_contracts.core import Contract
from repohive_db import AgentRun, GithubInstallation, PlanBoard, PlanItem, Repository
from repohive_github import GitHubBaseReader
from sqlalchemy import desc, select

from .repo_health import gated_agents_for_entitlements, resolve_tenant_entitlements
from .runs import dispatch, queue_run
from .runtime import Session, lookup, require_maintainer, scoped, workspace_access

router = APIRouter(
    prefix="/api/v1/plan-boards",
    dependencies=[Depends(workspace_access)],
    tags=["plan-boards"],
)


def repo_key_prefix(full_name: str) -> str:
    repo_name = full_name.split("/")[-1]
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", repo_name) if p]
    if len(parts) >= 2:
        prefix = "".join(p[0].upper() for p in parts[:4])
    elif parts:
        prefix = parts[0][:3].upper()
    else:
        prefix = "TASK"
    return prefix or "TASK"


def _normalize_status(raw: str) -> str:
    if raw == "pending":
        return "proposed"
    return raw


def _done_keys(tasks: list[PlanItem]) -> set[str]:
    return {t.key for t in tasks if t.status == "done"}


def find_next_ready_task(
    tasks: list[PlanItem], requested_key: str | None = None
) -> tuple[PlanItem | None, str | None]:
    """Return (task, reason_if_none) for the next approved, dependency-ready task."""
    done = _done_keys(tasks)
    ordered = sorted(tasks, key=lambda t: (t.position, t.key))
    if requested_key:
        target = next((t for t in ordered if t.key.lower() == requested_key.lower()), None)
        if target is None:
            return None, f"Task `{requested_key}` was not found on this issue's plan board."
        if target.status == "done":
            return None, f"Task `{target.key}` is already done."
        if target.status != "approved":
            return (
                None,
                f"Task `{target.key}` is currently `{_normalize_status(target.status)}` and must be approved before building.",
            )
        blocked = [d for d in (target.depends_on or []) if d not in done]
        if blocked:
            return (
                None,
                f"Task `{target.key}` is blocked by unfinished dependencies: {', '.join(blocked)}.",
            )
        return target, None

    approved = [t for t in ordered if t.status == "approved"]
    if not approved:
        proposed = [t for t in ordered if t.status in {"pending", "proposed"}]
        if proposed:
            return (
                None,
                "No tasks are approved yet. Approve one or more tasks on the Plan & Build Board first.",
            )
        if all(t.status == "done" for t in ordered) and ordered:
            return None, "All tasks on this plan board are already done."
        return None, "No approved tasks are ready to build right now."

    for t in approved:
        blocked = [d for d in (t.depends_on or []) if d not in done]
        if not blocked:
            return t, None
    return (
        None,
        "All approved tasks are waiting on unfinished dependencies. Merge or complete prerequisite tasks first.",
    )


def _compute_board_status(tasks: list[PlanItem]) -> str:
    if not tasks:
        return "pending_approval"
    if all(t.status == "done" for t in tasks):
        return "done"
    if any(t.status == "in_progress" for t in tasks):
        return "in_progress"
    if any(t.status in {"approved", "done"} for t in tasks):
        return "approved"
    return "pending_approval"


async def _latest_runs_by_task(s: Session, task_ids: list[UUID]) -> dict[UUID, AgentRun]:
    if not task_ids:
        return {}
    rows = (
        await s.scalars(
            scoped(s, AgentRun)
            .where(AgentRun.task_id.in_(task_ids))
            .order_by(desc(AgentRun.queued_at), desc(AgentRun.started_at), desc(AgentRun.id))
        )
    ).all()
    out: dict[UUID, AgentRun] = {}
    for r in rows:
        if r.task_id and r.task_id not in out:
            out[r.task_id] = r
    return out


def _task_detail_dto(
    board: PlanBoard,
    task: PlanItem,
    done_keys: set[str],
    latest_run: AgentRun | None,
) -> PlanTaskDetailDTO:
    norm_status = _normalize_status(task.status)
    blocked = [d for d in (task.depends_on or []) if d not in done_keys]
    ready = norm_status == "approved" and not blocked and (
        latest_run is None or latest_run.status not in {RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.VERIFYING, RunStatus.WRITING}
    )
    pr_url = getattr(task, "pr_url", None) or (getattr(latest_run, "pr_url", None) if latest_run else None)
    pr_merged = bool(getattr(task, "pr_merged", False))
    return PlanTaskDetailDTO(
        id=task.id,
        board_id=board.id,
        repo_id=board.repo_id,
        issue_number=board.issue_number,
        key=task.key,
        position=task.position,
        title=task.title,
        description=getattr(task, "description", None),
        file_scope=list(task.file_scope or []),
        depends_on=list(task.depends_on or []),
        status=norm_status,
        ready_to_build=ready,
        blocked_by=blocked,
        latest_run_id=latest_run.id if latest_run else None,
        latest_run_status=latest_run.status.value if latest_run else None,
        pr_number=getattr(task, "pr_number", None),
        pr_url=pr_url,
        pr_merged=pr_merged,
        can_mark_done=pr_merged and norm_status != "done",
    )


def _board_summary_dto(
    board: PlanBoard,
    repo_full_name: str,
    tasks: list[PlanItem],
) -> PlanBoardSummaryDTO:
    return PlanBoardSummaryDTO(
        id=board.id,
        repo_id=board.repo_id,
        repo_full_name=repo_full_name,
        issue_number=board.issue_number,
        issue_title=getattr(board, "issue_title", None),
        issue_url=f"https://github.com/{repo_full_name}/issues/{board.issue_number}",
        plan_run_id=getattr(board, "plan_run_id", None),
        status=_compute_board_status(tasks),
        auto_run_next=bool(getattr(board, "auto_run_next", False)),
        total_tasks=len(tasks),
        approved_tasks=sum(1 for t in tasks if t.status == "approved"),
        done_tasks=sum(1 for t in tasks if t.status == "done"),
        in_progress_tasks=sum(1 for t in tasks if t.status == "in_progress"),
        created_at=getattr(board, "created_at", None),
    )


async def _load_board_detail(s: Session, board_id: UUID) -> PlanBoardDetailDTO:
    board = await lookup(s, PlanBoard, board_id)
    repo = await lookup(s, Repository, board.repo_id)
    tasks = (
        await s.scalars(
            scoped(s, PlanItem)
            .where(PlanItem.board_id == board.id)
            .order_by(PlanItem.position, PlanItem.key)
        )
    ).all()
    done_keys = _done_keys(tasks)
    runs_by_task = await _latest_runs_by_task(s, [t.id for t in tasks])
    summary = _board_summary_dto(board, repo.full_name, tasks)
    return PlanBoardDetailDTO(
        **summary.model_dump(),
        tasks=[_task_detail_dto(board, t, done_keys, runs_by_task.get(t.id)) for t in tasks],
    )


@router.get("", response_model=list[PlanBoardSummaryDTO])
async def list_plan_boards(s: Session):
    boards = (
        await s.scalars(
            scoped(s, PlanBoard).order_by(desc(PlanBoard.created_at), desc(PlanBoard.issue_number))
        )
    ).all()
    if not boards:
        return []
    repos = {
        r.id: r.full_name
        for r in (await s.scalars(scoped(s, Repository))).all()
    }
    all_tasks = (
        await s.scalars(
            scoped(s, PlanItem)
            .where(PlanItem.board_id.in_([b.id for b in boards]))
            .order_by(PlanItem.position)
        )
    ).all()
    by_board: dict[UUID, list[PlanItem]] = {}
    for t in all_tasks:
        by_board.setdefault(t.board_id, []).append(t)
    return [
        _board_summary_dto(b, repos.get(b.repo_id, str(b.repo_id)), by_board.get(b.id, []))
        for b in boards
    ]


@router.get("/{board_id}", response_model=PlanBoardDetailDTO)
async def get_plan_board(board_id: UUID, s: Session):
    return await _load_board_detail(s, board_id)


class BoardUpdateInput(Contract):
    auto_run_next: bool | None = None
    issue_title: str | None = None


@router.patch(
    "/{board_id}",
    response_model=PlanBoardSummaryDTO,
    dependencies=[require_maintainer],
)
async def update_plan_board(board_id: UUID, data: BoardUpdateInput, s: Session):
    board = await lookup(s, PlanBoard, board_id)
    if data.auto_run_next is not None:
        board.auto_run_next = data.auto_run_next
    if data.issue_title is not None:
        board.issue_title = data.issue_title.strip() or None
    await s.flush()
    detail = await _load_board_detail(s, board_id)
    return PlanBoardSummaryDTO(**detail.model_dump(exclude={"tasks"}))


@router.post(
    "/{board_id}/approve-all",
    response_model=PlanBoardDetailDTO,
    dependencies=[require_maintainer],
)
async def approve_all_board_tasks(board_id: UUID, s: Session):
    board = await lookup(s, PlanBoard, board_id)
    tasks = (
        await s.scalars(scoped(s, PlanItem).where(PlanItem.board_id == board.id))
    ).all()
    for t in tasks:
        if t.status in {"pending", "proposed"}:
            t.status = "approved"
    board.status = _compute_board_status(tasks)
    await s.flush()
    return await _load_board_detail(s, board_id)


class CreateBoardTaskInput(Contract):
    key: str | None = Field(default=None, max_length=32)
    title: str = Field(min_length=1, max_length=240)
    description: str | None = Field(default=None, max_length=4000)
    file_scope: list[str] = Field(min_length=1)
    depends_on: list[str] = Field(default_factory=list)


@router.post(
    "/{board_id}/tasks",
    response_model=PlanTaskDetailDTO,
    status_code=201,
    dependencies=[require_maintainer],
)
async def create_board_task(board_id: UUID, data: CreateBoardTaskInput, s: Session):
    board = await lookup(s, PlanBoard, board_id)
    repo = await lookup(s, Repository, board.repo_id)
    existing = (
        await s.scalars(
            scoped(s, PlanItem).where(PlanItem.board_id == board.id).order_by(PlanItem.position)
        )
    ).all()
    existing_keys = {t.key for t in existing}
    if data.key and data.key.strip():
        key = data.key.strip()
    else:
        prefix = repo_key_prefix(repo.full_name)
        idx = len(existing) + 1
        while f"{prefix}-{idx}" in existing_keys:
            idx += 1
        key = f"{prefix}-{idx}"
    if key in existing_keys:
        raise HTTPException(409, f"Task key '{key}' already exists on this plan board")
    graph = {t.key: list(t.depends_on or []) for t in existing}
    graph[key] = list(data.depends_on)
    try:
        validate_task_dependencies(graph)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    next_pos = max((t.position for t in existing), default=-1) + 1
    item = PlanItem(
        tenant_id=s.info["tenant_id"],
        board_id=board.id,
        key=key,
        position=next_pos,
        title=data.title.strip(),
        description=(data.description.strip() if data.description else None),
        file_scope=[p.strip() for p in data.file_scope if p.strip()],
        depends_on=list(data.depends_on),
        status="proposed",
    )
    s.add(item)
    await s.flush()
    done_keys = _done_keys(existing)
    return _task_detail_dto(board, item, done_keys, None)


class UpdateBoardTaskInput(Contract):
    title: str | None = Field(default=None, min_length=1, max_length=240)
    description: str | None = Field(default=None, max_length=4000)
    file_scope: list[str] | None = None
    depends_on: list[str] | None = None
    status: Literal["proposed", "pending", "approved", "in_progress", "done", "failed"] | None = None
    force: bool = False


@router.patch(
    "/{board_id}/tasks/{task_id}",
    response_model=PlanTaskDetailDTO,
    dependencies=[require_maintainer],
)
async def update_board_task(
    board_id: UUID, task_id: UUID, data: UpdateBoardTaskInput, s: Session
):
    board = await lookup(s, PlanBoard, board_id)
    item = await lookup(s, PlanItem, task_id)
    if item.board_id != board.id:
        raise HTTPException(404, "Task not found on this plan board")
    tasks = (
        await s.scalars(scoped(s, PlanItem).where(PlanItem.board_id == board.id))
    ).all()

    if data.title is not None:
        item.title = data.title.strip()
    if data.description is not None:
        item.description = data.description.strip() or None
    if data.file_scope is not None:
        cleaned = [p.strip() for p in data.file_scope if p.strip()]
        if not cleaned:
            raise HTTPException(422, "file_scope must include at least one path or glob")
        item.file_scope = cleaned
    if data.depends_on is not None:
        graph = {t.key: list(t.depends_on or []) for t in tasks}
        graph[item.key] = list(data.depends_on)
        try:
            validate_task_dependencies(graph)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        item.depends_on = list(data.depends_on)
    if data.status is not None:
        new_status = "proposed" if data.status == "pending" else data.status
        if new_status == "done" and not getattr(item, "pr_merged", False) and not data.force:
            raise HTTPException(
                409,
                "Tasks can only be marked done after their Build pull request is merged.",
            )
        item.status = new_status

    board.status = _compute_board_status(tasks)
    await s.flush()
    done_keys = _done_keys(tasks)
    runs_by_task = await _latest_runs_by_task(s, [item.id])
    return _task_detail_dto(board, item, done_keys, runs_by_task.get(item.id))


@router.delete(
    "/{board_id}/tasks/{task_id}",
    status_code=204,
    response_class=Response,
    dependencies=[require_maintainer],
)
async def delete_board_task(board_id: UUID, task_id: UUID, s: Session):
    board = await lookup(s, PlanBoard, board_id)
    item = await lookup(s, PlanItem, task_id)
    if item.board_id != board.id:
        raise HTTPException(404, "Task not found on this plan board")
    if item.status not in {"pending", "proposed"}:
        raise HTTPException(409, "Only proposed tasks can be deleted")
    tasks = (
        await s.scalars(scoped(s, PlanItem).where(PlanItem.board_id == board.id))
    ).all()
    dependents = [t.key for t in tasks if item.key in (t.depends_on or []) and t.id != item.id]
    if dependents:
        raise HTTPException(
            409, f"Cannot delete task '{item.key}'; depended on by {', '.join(dependents)}"
        )
    await s.delete(item)
    await s.flush()
    remaining = [t for t in tasks if t.id != item.id]
    board.status = _compute_board_status(remaining)
    await s.flush()
    return Response(status_code=204)


@router.post(
    "/{board_id}/tasks/{task_id}/run-build",
    response_model=AgentRunDTO,
    status_code=201,
    dependencies=[require_maintainer],
)
async def run_build_for_task(board_id: UUID, task_id: UUID, request: Request, s: Session):
    board = await lookup(s, PlanBoard, board_id)
    repo = await lookup(s, Repository, board.repo_id)
    item = await lookup(s, PlanItem, task_id)
    if item.board_id != board.id:
        raise HTTPException(404, "Task not found on this plan board")

    entitlements = await resolve_tenant_entitlements(s, request.app.state.settings)
    if "build" in gated_agents_for_entitlements(entitlements):
        raise HTTPException(403, "Build requires the Team plan or higher.")

    tasks = (
        await s.scalars(scoped(s, PlanItem).where(PlanItem.board_id == board.id))
    ).all()
    done_keys = _done_keys(tasks)
    if item.status != "approved":
        raise HTTPException(
            409,
            f"Task '{item.key}' must be approved before starting Build (currently {_normalize_status(item.status)}).",
        )
    blocked = [d for d in (item.depends_on or []) if d not in done_keys]
    if blocked:
        raise HTTPException(
            409,
            f"Task '{item.key}' is blocked by unfinished dependencies: {', '.join(blocked)}.",
        )

    install = await lookup(s, GithubInstallation, repo.installation_id)
    if not repo.enabled or repo.paused or install.suspended_at is not None:
        raise HTTPException(403, "Repository or installation is not active")

    access = request.app.state.access(install, repo)
    reader = await GitHubBaseReader.at_branch(access, repo.default_branch or "main")
    context = {
        "actor": None,
        "number": board.issue_number,
        "head_sha": None,
        "base_branch": repo.default_branch or "main",
        "request": (
            f"Implement approved plan task {item.key}: {item.title}\n"
            f"Issue #{board.issue_number}: {board.issue_title or ''}\n"
            f"{item.description or ''}\n"
            f"Allowed file scope: {', '.join(item.file_scope)}"
        ).strip(),
    }
    run = await queue_run(
        request,
        s,
        repo,
        "build",
        "console_build",
        reader.base_sha,
        context,
        task_id=item.id,
    )
    item.status = "in_progress"
    board.status = "in_progress"
    await s.flush()
    run_id = run.id
    tid = s.info["tenant_id"]
    dto = AgentRunDTO.model_validate(run)
    await dispatch(request, run_id, tid)
    return dto
