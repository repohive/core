from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field
from repohive_billing import FeatureKey
from repohive_contracts.core import Contract
from repohive_db import Repository, ScheduledRun
from sqlalchemy import desc

from .control_plane import _actor_info, record_audit_log, require_feature
from .runs import dispatch, queue_run
from .runtime import Session, lookup, require_maintainer, scoped, tenant_ids, workspace_access

router = APIRouter(
    prefix="/api/v1/schedules",
    dependencies=[Depends(workspace_access), require_feature(FeatureKey.OPS_SCHEDULED_RUNS)],
    tags=["schedules"],
)

ScheduleAgent = Literal["bump_deps", "rebase", "triage", "review", "fix"]


def _parse_cron_field(field: str, min_val: int, max_val: int, *, is_dow: bool = False) -> set[int]:
    values: set[int] = set()
    parts = field.split(",")
    for part in parts:
        part = part.strip()
        if not part:
            raise ValueError("Empty cron segment")
        step = 1
        if "/" in part:
            base, step_str = part.split("/", 1)
            if not step_str.isdigit() or int(step_str) <= 0:
                raise ValueError(f"Invalid cron step: {part}")
            step = int(step_str)
        else:
            base = part
        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            a_str, b_str = base.split("-", 1)
            if not (a_str.isdigit() and b_str.isdigit()):
                raise ValueError(f"Invalid cron range: {part}")
            start, end = int(a_str), int(b_str)
        else:
            if not base.isdigit():
                raise ValueError(f"Invalid cron value: {part}")
            val = int(base)
            if is_dow and val == 7:
                val = 0
            start, end = val, val
        if is_dow and end == 7:
            end = 6
            values.add(0)
        if start < min_val or end > max_val or start > end:
            raise ValueError(f"Cron value out of range ({min_val}-{max_val}): {part}")
        for v in range(start, end + 1, step):
            values.add(0 if (is_dow and v == 7) else v)
    if not values:
        raise ValueError("Cron field resolved to empty set")
    return values


def parse_cron_expr(expr: str) -> tuple[set[int], set[int], set[int], set[int], set[int]]:
    fields = expr.strip().split()
    if len(fields) != 5:
        raise ValueError("Cron expression must have exactly 5 fields: min hour dom month dow")
    minutes = _parse_cron_field(fields[0], 0, 59)
    hours = _parse_cron_field(fields[1], 0, 23)
    doms = _parse_cron_field(fields[2], 1, 31)
    months = _parse_cron_field(fields[3], 1, 12)
    dows = _parse_cron_field(fields[4], 0, 7, is_dow=True)
    return minutes, hours, doms, months, dows


def validate_timezone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name.strip())
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ValueError(f"Invalid IANA timezone: {tz_name}") from exc


def compute_next_run_at(
    cron_expr: str, tz_name: str = "UTC", after_dt: datetime | None = None
) -> datetime:
    minutes, hours, doms, months, dows = parse_cron_expr(cron_expr)
    tz = validate_timezone(tz_name)
    base = (after_dt or datetime.now(UTC)).astimezone(tz)
    candidate = base.replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = candidate + timedelta(days=366 * 2)

    dom_wild = cron_expr.strip().split()[2] == "*"
    dow_wild = cron_expr.strip().split()[4] == "*"

    while candidate <= limit:
        if candidate.month not in months:
            if candidate.month == 12:
                candidate = candidate.replace(
                    year=candidate.year + 1, month=1, day=1, hour=0, minute=0
                )
            else:
                candidate = candidate.replace(
                    month=candidate.month + 1, day=1, hour=0, minute=0
                )
            continue
        # Python weekday(): Mon=0..Sun=6; cron dow: Sun=0, Mon=1..Sat=6
        cron_dow = (candidate.weekday() + 1) % 7
        dom_match = candidate.day in doms
        dow_match = cron_dow in dows
        if dom_wild and dow_wild:
            day_ok = True
        elif dom_wild:
            day_ok = dow_match
        elif dow_wild:
            day_ok = dom_match
        else:
            day_ok = dom_match or dow_match
        if not day_ok:
            candidate = (candidate + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if candidate.hour not in hours:
            candidate = (candidate + timedelta(hours=1)).replace(minute=0)
            continue
        if candidate.minute not in minutes:
            candidate = candidate + timedelta(minutes=1)
            continue
        return candidate.astimezone(UTC)
    raise ValueError("Could not find a matching future run time within 2 years")


class ScheduledRunDTO(Contract):
    id: UUID
    repo_id: UUID
    repo_full_name: str | None = None
    agent: str
    name: str
    cron_expr: str
    timezone: str
    enabled: bool
    last_run_at: datetime | None = None
    next_run_at: datetime | None = None
    last_run_id: UUID | None = None
    created_at: datetime
    updated_at: datetime


class CreateScheduledRunInput(Contract):
    repo_id: UUID
    agent: ScheduleAgent
    name: str = Field(min_length=1, max_length=120)
    cron_expr: str = Field(min_length=9, max_length=100)
    timezone: str = Field(default="UTC", max_length=64)
    enabled: bool = True


class UpdateScheduledRunInput(Contract):
    repo_id: UUID | None = None
    agent: ScheduleAgent | None = None
    name: str | None = Field(default=None, min_length=1, max_length=120)
    cron_expr: str | None = Field(default=None, min_length=9, max_length=100)
    timezone: str | None = Field(default=None, max_length=64)
    enabled: bool | None = None


class TriggerScheduleResultDTO(Contract):
    schedule_id: UUID
    run_id: UUID
    status: str
    next_run_at: datetime | None = None


def _to_dto(row: ScheduledRun, repo_names: dict[UUID, str]) -> ScheduledRunDTO:
    return ScheduledRunDTO(
        id=row.id,
        repo_id=row.repo_id,
        repo_full_name=repo_names.get(row.repo_id),
        agent=row.agent,
        name=row.name,
        cron_expr=row.cron_expr,
        timezone=row.timezone,
        enabled=row.enabled,
        last_run_at=row.last_run_at,
        next_run_at=row.next_run_at,
        last_run_id=row.last_run_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _trigger_schedule_in_session(
    request: Request, s: Session, sched: ScheduledRun, *, actor: str = "scheduler"
) -> UUID:
    repo = await lookup(s, Repository, sched.repo_id)
    now = datetime.now(UTC)
    run = await queue_run(
        request,
        s,
        repo,
        sched.agent,
        f"schedule:{sched.id}:{now.strftime('%Y%m%dT%H%M%SZ')}",
        "HEAD",
        {
            "schedule_id": str(sched.id),
            "schedule_name": sched.name,
            "triggered_by": actor,
            "base_branch": repo.default_branch,
        },
    )
    sched.last_run_at = now
    sched.last_run_id = run.id
    if sched.enabled:
        sched.next_run_at = compute_next_run_at(sched.cron_expr, sched.timezone, now)
    await s.flush()
    return run.id


@router.get("", response_model=list[ScheduledRunDTO])
async def list_schedules(s: Session):
    rows = (
        await s.scalars(scoped(s, ScheduledRun).order_by(desc(ScheduledRun.created_at)))
    ).all()
    repos = (await s.scalars(scoped(s, Repository))).all()
    repo_names = {r.id: r.full_name for r in repos}
    return [_to_dto(row, repo_names) for row in rows]


@router.post("", response_model=ScheduledRunDTO, status_code=201, dependencies=[require_maintainer])
async def create_schedule(data: CreateScheduledRunInput, request: Request, s: Session):
    tid = s.info["tenant_id"]
    repo = await lookup(s, Repository, data.repo_id)
    try:
        next_run = compute_next_run_at(data.cron_expr, data.timezone)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    sched = ScheduledRun(
        tenant_id=tid,
        repo_id=repo.id,
        agent=data.agent,
        name=data.name.strip(),
        cron_expr=data.cron_expr.strip(),
        timezone=data.timezone.strip(),
        enabled=data.enabled,
        next_run_at=next_run if data.enabled else None,
    )
    s.add(sched)
    await s.flush()

    uid, email = await _actor_info(request, s)
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="schedules.created",
        resource_type="scheduled_run",
        resource_id=str(sched.id),
        summary=f"Created schedule '{sched.name}' ({sched.agent} @ {sched.cron_expr} {sched.timezone})",
        metadata={"repo": repo.full_name, "agent": sched.agent, "cron_expr": sched.cron_expr},
    )
    return _to_dto(sched, {repo.id: repo.full_name})


@router.patch("/{schedule_id}", response_model=ScheduledRunDTO, dependencies=[require_maintainer])
async def update_schedule(
    schedule_id: UUID, data: UpdateScheduledRunInput, request: Request, s: Session
):
    sched = await lookup(s, ScheduledRun, schedule_id)
    if data.repo_id is not None:
        await lookup(s, Repository, data.repo_id)
        sched.repo_id = data.repo_id
    if data.agent is not None:
        sched.agent = data.agent
    if data.name is not None:
        sched.name = data.name.strip()
    if data.cron_expr is not None:
        sched.cron_expr = data.cron_expr.strip()
    if data.timezone is not None:
        sched.timezone = data.timezone.strip()
    if data.enabled is not None:
        sched.enabled = data.enabled

    try:
        sched.next_run_at = (
            compute_next_run_at(sched.cron_expr, sched.timezone) if sched.enabled else None
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    await s.flush()
    await s.refresh(sched)
    repo = await lookup(s, Repository, sched.repo_id)
    uid, email = await _actor_info(request, s)
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="schedules.updated",
        resource_type="scheduled_run",
        resource_id=str(sched.id),
        summary=f"Updated schedule '{sched.name}'",
        metadata={"enabled": sched.enabled, "cron_expr": sched.cron_expr},
    )
    return _to_dto(sched, {repo.id: repo.full_name})


@router.delete("/{schedule_id}", dependencies=[require_maintainer])
async def delete_schedule(schedule_id: UUID, request: Request, s: Session):
    sched = await lookup(s, ScheduledRun, schedule_id)
    name = sched.name
    await s.delete(sched)
    await s.flush()

    uid, email = await _actor_info(request, s)
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="schedules.deleted",
        resource_type="scheduled_run",
        resource_id=str(schedule_id),
        summary=f"Deleted schedule '{name}'",
        metadata={},
    )
    return {"status": "deleted", "id": str(schedule_id)}


@router.post("/{schedule_id}/trigger", response_model=TriggerScheduleResultDTO, dependencies=[require_maintainer])
async def trigger_schedule(schedule_id: UUID, request: Request, s: Session):
    tid = s.info["tenant_id"]
    sched = await lookup(s, ScheduledRun, schedule_id)
    uid, email = await _actor_info(request, s)
    run_id = await _trigger_schedule_in_session(request, s, sched, actor=email)
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="schedules.triggered",
        resource_type="scheduled_run",
        resource_id=str(sched.id),
        summary=f"Manually triggered schedule '{sched.name}' (run {run_id})",
        metadata={"run_id": str(run_id)},
    )
    await s.commit()
    await dispatch(request, run_id, tid)
    return TriggerScheduleResultDTO(
        schedule_id=sched.id,
        run_id=run_id,
        status="queued",
        next_run_at=sched.next_run_at,
    )


async def dispatch_due_schedules(app, *, now: datetime | None = None) -> int:
    """Queue and dispatch any enabled schedules whose next_run_at <= now."""
    current = now or datetime.now(UTC)
    request = Request({"type": "http", "app": app, "headers": []})
    dispatched: list[tuple[UUID, UUID]] = []
    for tid in await tenant_ids(app.state.db, app.state.settings.default_tenant_id):
        async with app.state.db.tenant_session(tid) as s:
            stmt = scoped(s, ScheduledRun).where(
                ScheduledRun.enabled.is_(True),
                ScheduledRun.next_run_at.is_not(None),
                ScheduledRun.next_run_at <= current,
            )
            if s.get_bind().dialect.name == "postgresql":
                stmt = stmt.with_for_update(skip_locked=True)
            due = (await s.scalars(stmt)).all()
            for sched in due:
                try:
                    run_id = await _trigger_schedule_in_session(
                        request, s, sched, actor="cron-scheduler"
                    )
                    dispatched.append((run_id, tid))
                except Exception:
                    structlog.get_logger().warning(
                        "schedule.dispatch.failed", schedule_id=str(sched.id), tenant_id=str(tid)
                    )
                    try:
                        sched.next_run_at = compute_next_run_at(
                            sched.cron_expr, sched.timezone, current
                        )
                    except ValueError:
                        sched.enabled = False
    for run_id, tid in dispatched:
        try:
            await dispatch(request, run_id, tid)
        except Exception:
            structlog.get_logger().warning("schedule.workflow.dispatch_failed", run_id=str(run_id))
    return len(dispatched)


async def run_schedule_ticker(app):
    """Background loop checking due scheduled runs every 30 seconds."""
    while True:
        try:
            await dispatch_due_schedules(app)
        except Exception:
            structlog.get_logger().exception("schedule.ticker.failed")
        await asyncio.sleep(30)
